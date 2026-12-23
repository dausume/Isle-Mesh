#!/usr/bin/env python3
"""Reconcile versioned images into existing Compose deployments, preserving config.
Targets come from the reviewed release; project/config/env come from Docker's
existing deployment labels. No rejoin, source build, network recreation or down.
"""
import json,os,re,subprocess,sys,time
from pathlib import Path
from catalog_artifacts import fetch,CACHE,descriptor
from image_identity import verify_archive,admit_installed,digest
from operations import atomic
import gentle
CANONICAL=Path('/etc/isle-mesh/device-name')
DESIRED=Path('/var/lib/isle-mesh/desired-release.json')
OVERLAYS=Path('/var/lib/isle-mesh/runtime-overlays')
PUBLISHED_RUNTIME='https://apt.isle/runtime/'
def run(argv,**kwargs):return subprocess.run(argv,check=True,**kwargs)
def inspect(name):return json.loads(run(['docker','inspect',name],capture_output=True,text=True).stdout)[0]
def targets(release,mode,source=False):
    mapping=release.get('runtimes',{})
    if not isinstance(mapping,dict) or set(mapping)-{'core','remote'}:raise ValueError('Invalid runtime roles')
    rows=mapping.get(mode,[])
    if not isinstance(rows,list):raise ValueError('Invalid runtime target list')
    names=set()
    from urllib.parse import urlsplit
    for item in rows:
        if not isinstance(item,dict):raise ValueError('Invalid runtime target')
        name=item.get('container')
        if not isinstance(name,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}',name) or name in names:raise ValueError('Invalid/duplicate runtime container')
        names.add(name)
        image=item.get('image',{})
        ref=image.get('ref')
        if not isinstance(ref,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_./:@-]{0,255}',ref):raise ValueError('Invalid image reference')
        digest(image.get('configDigest'))
        if 'manifestDigest' in image:digest(image['manifestDigest'])
        if source:
            # A manifest to publish names, for each image, a file beside it (`source`) or, for an image the
            # release does not change, the file the core publishes already.
            if not isinstance(image.get('archive',{}).get('source'),str):
                kept=descriptor(image.get('archive'))
                if kept['url']!=PUBLISHED_RUNTIME+kept['sha256']+'.tar':raise ValueError('Runtime image source required: a file beside the manifest, or the published file as '+PUBLISHED_RUNTIME+'<sha256>.tar')
        else:descriptor(image.get('archive'))
        timeout=item.get('readinessTimeoutSeconds',180)
        if type(timeout)is not int or not 30<=timeout<=600:raise ValueError('Invalid runtime readiness timeout')
        if 'healthUrl' in item:
            u=urlsplit(item['healthUrl'])
            if u.scheme!='https' or not (u.hostname or '').endswith('.isle') or u.username or u.password or u.fragment:raise ValueError('Invalid runtime health URL')
    return rows

def storage_gate(directory,name):
    """Contract section 4: an app with /etc/isle-mesh/apps/<app>/storage-bind.json is never (re)started unless
    `isle storage check --dataset D` passes.  Returns None when the app may start, else the words refusing it."""
    bind=Path(directory)/'storage-bind.json'
    if not bind.is_file():return None
    try:
        dataset=json.loads(bind.read_text()).get('dataset')
        import storage_cli
        if not isinstance(dataset,str):raise ValueError('storage-bind.json names no dataset')
        code,found=storage_cli.check_dataset(dataset)
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError) as e:
        return 'storage check could not run for '+name+': '+str(e)
    return None if code==0 else 'storage check failed for dataset '+dataset+' (app '+name+'): '+json.dumps(found,sort_keys=True)

def slot_gate(directory):
    """An app that declares storage slots is never (re)started unless every slot is bound, its partition is there,
    and its overlay gives the folders that are bound now.  Returns None when the app may start."""
    if not (Path(directory)/'storage-slots.json').exists():return None
    import storage_slot_start
    return storage_slot_start.gate(directory)

def reconcile(release,mode):
    rows=targets(release,mode)
    if not rows:return
    refused=[]
    OVERLAYS.mkdir(parents=True,exist_ok=True,mode=0o700)
    for item in rows:
        name=item['container']
        if not isinstance(name,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}',name):raise ValueError('Invalid runtime container')
        previous=inspect(name);labels=previous['Config'].get('Labels',{})
        project=labels['com.docker.compose.project'];service=labels['com.docker.compose.service']
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}',service):raise ValueError('Invalid Compose service')
        directory=Path(labels['com.docker.compose.project.working_dir'])
        files=[Path(p) for p in labels['com.docker.compose.project.config_files'].split(',')]
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,127}',project) or not directory.is_dir() or not files or any(not p.is_absolute() or not p.is_file() for p in files):raise ValueError('Existing Compose deployment metadata is incomplete')
        why=storage_gate(directory,name) or slot_gate(directory)
        if why:
            print('runtime reconcile: refusing to restart '+name+': '+why,file=sys.stderr);refused.append(name);continue
        overlay=OVERLAYS/(project+'.json');files=[p for p in files if p!=overlay]
        image=item['image'];artifact=image['archive']
        path=fetch(artifact,CACHE/'runtime'/(artifact['sha256']+'.tar'))
        verified=verify_archive(path,image)
        current=subprocess.run(['docker','image','inspect','--format','{{.Id}}',image['ref']],capture_output=True,text=True)
        if current.returncode or current.stdout.strip() not in verified:
            code=gentle.docker_load(path)
            if code:raise subprocess.CalledProcessError(code,['docker','load','--input',str(path)])
        actual=run(['docker','image','inspect','--format','{{.Id}}',image['ref']],capture_output=True,text=True).stdout.strip()
        admit_installed(actual,verified)
        config=json.loads(overlay.read_text()) if overlay.exists() else {'services':{}}
        config['services'][service]={'image':actual}
        if name in ('isle-vlan-agent','isle-remote-agent'):
            # Upgrade the standard main config with the admitted CLI package;
            # Compose merges mounts by target, preserving all registry/trust/data.
            main=Path(__file__).resolve().parents[2]/'isle-agent/isle-vlan-agent/nginx.conf'
            config['services'][service]['volumes']=[str(main)+':/etc/nginx/nginx.conf:ro']
        if name=='prf-isle-backend':
            from dns_publication import resolver
            from identity_provider import local_record,backend_environment
            config['services'][service].update({
                'environment':{'ISLE_CORE_API':'https://api.polari.isle','POLARI_INSTANCE_NAME':'polari','POLARI_MACHINE_NAME':CANONICAL.read_text().strip(),'SSL_CERT_FILE':'/etc/isle-trust/ca-certificates.crt',
                               'REQUESTS_CA_BUNDLE':'/etc/isle-trust/ca-certificates.crt',**backend_environment(local_record())},
                'volumes':['/etc/ssl/certs:/etc/isle-trust:ro'], 'dns':[resolver()]})
        # Keep recovery information separate from immutable package files.
        before=OVERLAYS/(project+'-'+service+'-before.json')
        if not before.exists():atomic(before,{'image':previous['Image'],'files':[str(p) for p in files]},0o600)
        atomic(overlay,config,0o600)
        # Replay only variables referenced by the existing Compose files. Never
        # export a container PATH/HOME/LD_PRELOAD into privileged host commands.
        needed=set()
        for file in files:needed.update(re.findall(r'\$\{([A-Za-z_][A-Za-z0-9_]*)',file.read_text()))
        oldenv=dict(v.split('=',1) for v in previous['Config'].get('Env',[]) if '=' in v)
        env=dict(os.environ)
        for key in needed-{'PATH','HOME','LD_PRELOAD','LD_LIBRARY_PATH','PYTHONPATH'}:
            if key in oldenv:env[key]=oldenv[key]
        if labels.get('isle.role')=='remote-proxy':
            canonical=CANONICAL.read_text().strip()
            if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}',canonical):raise ValueError('Invalid canonical device identity')
            env['ISLE_HOSTNAME']=canonical
        args=['docker','compose','--project-directory',str(directory),'-p',project]
        for file in files+[overlay]:args+=['-f',str(file)]
        run(args+['up','-d','--no-deps','--no-build','--pull','never',service],env=env)
        deadline=time.monotonic()+120
        while True:
            state=inspect(name)
            admit_installed(state['Image'],verified)
            if state['Config'].get('Image')!=actual:raise ValueError('Running container does not request the admitted image')
            health=state['State'].get('Health',{}).get('Status')
            if state['State'].get('Running') and health in (None,'healthy'):break
            if time.monotonic()>deadline and not busy_grace(deadline):raise RuntimeError('Runtime health did not converge: '+name)
            time.sleep(2)
    # Existing proxy must resolve upstreams again after containers change IPs.
    agent='isle-vlan-agent' if mode=='core' else 'isle-remote-agent'
    run(['docker','exec',agent,'nginx','-t']);run(['docker','exec',agent,'nginx','-s','reload'])
    for item in rows:
        if item['container'] in refused:continue
        if item.get('healthUrl'):
            from urllib.parse import urlsplit
            u=urlsplit(item['healthUrl'])
            if u.scheme!='https' or not (u.hostname or '').endswith('.isle') or u.username or u.password:raise ValueError('Invalid runtime health URL')
            wait_route(item['healthUrl'],item.get('readinessTimeoutSeconds',180))
    if refused:raise RuntimeError('Refused to restart (storage check failed): '+', '.join(refused))
    prune_cache(rows)

BUSY_EXTRA=900
def busy_grace(deadline):
    """Past a readiness deadline: True while the device is busy and BUSY_EXTRA has not run out too.  A busy device
    is not an unhealthy service; the wait goes on instead of failing the update."""
    return gentle.busy() is not None and time.monotonic()<deadline+BUSY_EXTRA

def prune_cache(rows,cache=None):
    """After a reconcile that converged: the downloaded image archives this release does not name are removed.
    The folder is only a download cache (a later update fetches what it needs again from apt.isle); left alone it
    grew by about 1.1 GB a release (pol-core, 2026-12-22: 14 GB of archives from November on).  Returns the names removed."""
    cache=Path(cache or CACHE/'runtime')
    keep={item['image']['archive']['sha256']+'.tar' for item in rows if isinstance(item.get('image',{}).get('archive',{}).get('sha256'),str)}
    removed=[]
    if not cache.is_dir() or not keep:return removed
    for path in sorted(cache.glob('*.tar')):
        if path.name in keep or not re.fullmatch(r'[0-9a-f]{64}\.tar',path.name):continue
        try:path.unlink();removed.append(path.name)
        except OSError:pass
    if removed:print('runtime reconcile: removed %d cached image archive(s) this release does not use' % len(removed))
    return removed

def wait_route(url,timeout):
    deadline=time.monotonic()+timeout
    while True:
        try:
            run(['curl','--http1.1','--fail','--silent','--show-error','--connect-timeout','3','--max-time','8','--output','/dev/null',url],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            return
        except subprocess.CalledProcessError as error:
            if time.monotonic()>=deadline and not busy_grace(deadline):raise RuntimeError('Trusted runtime readiness did not converge within '+str(timeout)+' seconds: '+url) from error
            time.sleep(2)


def main():
    if not DESIRED.exists():return
    if os.geteuid()!=0:raise PermissionError('Runtime reconciliation requires local administrator authorization')
    from update import validate
    release=validate(json.loads(DESIRED.read_text()))
    mode=Path('/etc/isle-mesh/agent/agent.mode').read_text().strip()
    if mode not in ('core','remote'):raise ValueError('No existing Isle membership')
    reconcile(release,mode)
if __name__=='__main__':
    try:main()
    except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError) as e:print('runtime reconcile: '+str(e),file=sys.stderr);sys.exit(1)
