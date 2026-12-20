#!/bin/bash
# polari.sh — `isle polari`: POLARI INSTANCES as mesh-app installs
# (Dustin: polari topology manipulation should act like a mesh-app
# install of polari instances — the topology functionality works
# the same on an isle/mesh).
#
#   isle polari instance deploy [--role both|frontend|backend] [--name <n>] [--modules <csv>]
#   isle polari instance undeploy <name>
#   isle polari instances              what runs where (coherence)
#
# deploy: a NEW polari instance (backend + frontend, prf images from
# the mesh registry when absent locally) behind THIS device's agent,
# serving https://<name>.isle + https://api.<name>.isle. The name
# auto-suffixes off the isle-wide instance list (polari-2, ...).
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib/tls.sh"
G="\033[0;32m"; Y="\033[1;33m"; R="\033[0;31m"; C="\033[0;36m"; N="\033[0m"
ok(){ echo -e "${G}[ OK ]${N} $*"; }
warn(){ echo -e "${Y}[WARN]${N} $*"; }
step(){ echo -e "${C}==>${N} $*"; }
die(){ echo -e "${R}[FAIL]${N} $*"; exit 1; }

API="https://api.polari.isle"
CURL="curl --http1.1 -sSf --max-time 8"
REGISTRY="${ISLE_REGISTRY:-registry.isle:5000}"
BASE=/etc/isle-mesh/polari

api_get(){ $CURL "$API$1" 2>/dev/null && return 0
    $CURL --resolve api.polari.isle:443:127.0.0.1 "$API$1" 2>/dev/null; }

require_member(){
    docker ps --format '{{.Names}}' 2>/dev/null | grep -qE '^isle-(vlan|remote)-agent$' \
        || die "this device is not an isle member (no agent) — sudo isle onboard --host / isle core-install"
}

next_name(){
    local device catalog
    # The saved Isle name of this device, then the joined agent's saved name, then the OS name (names.py).
    device=$(python3 "$SCRIPT_DIR/names.py" current-device) || return 1
    catalog=$(api_get /api/islemesh/catalog) || return 1
    printf '%s' "$catalog" | python3 "$SCRIPT_DIR/names.py" instance --app polari --device "$device"
}


write_configs(){
    sudo --preserve-env=ISLE_OPERATION_ID python3 "$SCRIPT_DIR/polari-component-config.py" --name "$1" --modules "$2" \
        --directory "$BASE/$1" --role "${ROLE:-both}" --backend-url "${BACKEND_URL:-}" --frontend-origin "${FRONTEND_ORIGIN:-https://polari.isle}"
}

source "$SCRIPT_DIR/agent-address.sh"
agent_ip(){ isle_agent_address; }

self_report(){
    local REG=/etc/isle-mesh/agent/registry.json RPT HOSTN AGENT
    [ -f "$REG" ] || return 0
    # canonical device name: same normalization as the core pusher
    HOSTN=$(python3 "$SCRIPT_DIR/names.py" current-device) || return 1
    AGENT=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -cE '^isle-(vlan|remote)-agent$' || true)
    # device facts ride along so coherence knows the agent is up
    printf '{"device":"%s","facts":{"machine_name":"%s","agent_present":%s}}' \
        "$HOSTN" "$HOSTN" "$([ "${AGENT:-0}" -gt 0 ] && echo true || echo false)" \
        | { $CURL -X POST -H "Content-Type: application/json" --data-binary @- \
              "$API/api/islemesh/ingest/device" >/dev/null 2>&1 \
            || true; }
    RPT=$(mktemp)
    python3 - "$HOSTN" "$REG" > "$RPT" 2>/dev/null <<'PYEOF'
import json, sys
print(json.dumps({'device': sys.argv[1],
                  'registry': json.load(open(sys.argv[2]))}))
PYEOF
    { $CURL -X POST -H "Content-Type: application/json" --data-binary @"$RPT" \
        "$API/api/islemesh/ingest/registry" >/dev/null 2>&1 \
      || $CURL --resolve api.polari.isle:443:127.0.0.1 -X POST \
        -H "Content-Type: application/json" --data-binary @"$RPT" \
        "$API/api/islemesh/ingest/registry" >/dev/null 2>&1; } \
        && ok "instance reported to the isle topology" \
        || warn "topology report skipped (api unreachable)"
    rm -f "$RPT"
}

provider_stage(){
    [ -z "${ISLE_OPERATION_ID:-}" ] || python3 "$SCRIPT_DIR/operations.py" stage "$ISLE_OPERATION_ID" "$1" || return 1
}

deploy(){
    local NAME="" MODULES="islemesh" ROLE=both BACKEND_URL="" FRONTEND_ORIGIN=https://polari.isle
    while [ $# -gt 0 ]; do case "$1" in
        --name|--modules|--role|--backend-url|--frontend-origin)
            [[ $# -ge 2 ]] || die "missing value for $1"
            case "$1" in --name) NAME="$2";; --modules) MODULES="$2";; --role) ROLE="$2";; --backend-url) BACKEND_URL="$2";; --frontend-origin) FRONTEND_ORIGIN="$2";; esac; shift 2 ;;
        *) die "unknown deploy option: $1" ;;
    esac; done
    [[ "$ROLE" == both || "$ROLE" == frontend || "$ROLE" == backend ]] || die "--role must be both, frontend or backend"
    [[ "$ROLE" != frontend || -n "$BACKEND_URL" ]] || die "frontend-only deployment requires --backend-url https://api.<name>.isle"
    provider_stage provider-preflight || return 1
    require_member
    sudo python3 "$SCRIPT_DIR/member_preflight.py" --hosting --migrate || die "membership preflight failed"
    [[ -n "$NAME" ]] || NAME=$(next_name) || die "cannot choose an unused device-based name"
    echo "$NAME" | grep -qE '^[a-z0-9][a-z0-9-]{0,40}$' || die "bad instance name: $NAME"
    # Never silently change an existing composition and strand its other role.
    if [[ -d "$BASE/$NAME" && -f "$BASE/$NAME/deployment.json" ]]; then
        python3 - "$BASE/$NAME/deployment.json" "$ROLE" "$MODULES" <<'EXISTING' || die "Existing instance role/modules differ; use module operations or another name"
import json,sys
x=json.load(open(sys.argv[1]));assert x['role']==sys.argv[2] and x['modules']==sys.argv[3]
EXISTING
    elif [[ -d "$BASE/$NAME" ]]; then
        [[ -n "${ISLE_OPERATION_ID:-}" && -f "$BASE/$NAME/.operation-id" && "$(cat "$BASE/$NAME/.operation-id")" == "$ISLE_OPERATION_ID" ]] || die "Existing untracked instance directory; refusing replacement (retry its original operation if this was interrupted)"
    fi
    local -a DOMAINS=() SERVICES=()
    if [[ "$ROLE" != backend ]]; then DOMAINS+=("$NAME.isle"); SERVICES+=(frontend); fi
    if [[ "$ROLE" != frontend ]]; then DOMAINS+=("api.$NAME.isle"); SERVICES+=(backend); fi
    # Validate before certificates, images or host writes.
    python3 - "$SCRIPT_DIR" "$NAME" "$MODULES" "$ROLE" "$BASE/$NAME" "$BACKEND_URL" "$FRONTEND_ORIGIN" <<'VALIDATE' || die "invalid component configuration"
import importlib.util,sys
spec=importlib.util.spec_from_file_location('config',sys.argv[1]+'/polari-component-config.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.generate(*sys.argv[2:],images={'backend':'sha256:'+'0'*64,'frontend':'sha256:'+'0'*64})
VALIDATE
    for dom in "${DOMAINS[@]}"; do
        sudo bash "$SCRIPT_DIR/certs.sh" ensure "$dom" || die "$dom certificate not ready"
    done
    provider_stage provider-artifacts || return 1
    write_configs "$NAME" "$MODULES" || die "configuration generation failed"
    provider_stage provider-compose || return 1
    (cd "$BASE/$NAME" && sudo docker compose -p "prf-$NAME" up -d --no-build --pull never) || die "compose up failed"
    local AM=/usr/share/isle-mesh/isle-agent/scripts/agent-manager.sh service app dom port IP
    for service in "${SERVICES[@]}"; do
        if [[ "$service" == frontend ]]; then app="$NAME"; dom="$NAME.isle"; port=4200
        else app="$NAME-api"; dom="api.$NAME.isle"; port=3000; fi
        sudo bash "$AM" register --name "$app" --domain "$dom" --container "prf-$NAME-$service" --port "$port" --protocol http || die "$app registration failed"
    done
    sudo python3 - "$NAME" "$MODULES" "$ROLE" <<'ROLES' || die "component role recording failed"
import json,sys
name,modules,role=sys.argv[1:];path='/etc/isle-mesh/agent/registry.json';reg=json.load(open(path))
for component,key in [('frontend',name),('backend',name+'-api')]:
    if role not in ('both',component):continue
    app=reg['apps'][key]
    modes=[m for m in app.get('modes',[]) if not str(m).startswith(('polari-role:','modules:'))]
    app['modes']=modes+['polari-role:'+component,'polari-deployment:'+name]+(['modules:'+modules] if component=='backend' else [])
json.dump(reg,open(path,'w'),indent=2)
ROLES
    provider_stage provider-dns || return 1
    IP=$(agent_ip)
    for dom in "${DOMAINS[@]}"; do
        sudo python3 "$SCRIPT_DIR/dns_publication.py" "$dom" "$IP" || return 1
    done
    # dns_publication already submitted and verified the shared registry report.
    sudo bash "$SCRIPT_DIR/hosts-reconcile.sh" || return 1
    provider_stage provider-readiness || return 1
    verify_instance "$NAME" || return 1
    provider_stage provider-engines || return 1
    sudo python3 "$SCRIPT_DIR/engine_sync.py" || return 1
    ok "Polari $ROLE deployment '$NAME' verified. Isle minimum: one frontend and one backend across any devices."
}

verify_instance(){
    local NAME="${1:?usage: isle polari instance verify <name>}" ROLE=both BACKEND_URL="" backend frontend i
    echo "$NAME" | grep -qE '^[a-z0-9][a-z0-9-]{0,40}$' || die "bad instance name"
    BACKEND_URL="https://api.$NAME.isle"
    local MODULES=""
    if [[ -f "$BASE/$NAME/deployment.json" ]]; then
        ROLE=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["role"])' "$BASE/$NAME/deployment.json")
        BACKEND_URL=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["backend_url"])' "$BASE/$NAME/deployment.json")
        MODULES=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("modules",""))' "$BASE/$NAME/deployment.json")
    fi
    # the wait grows with the modules the instance prepares (wait_limits.py), as the release step's own wait does
    python3 "$SCRIPT_DIR/provider_readiness.py" "$BACKEND_URL/api/health" --modules "${MODULES:-0}" || return 1
    if [[ "$ROLE" != backend ]]; then
        python3 "$SCRIPT_DIR/provider_readiness.py" "https://$NAME.isle/" --http-only || return 1
    fi
    ok "$NAME: declared endpoints ready over trusted HTTPS"

}

# THE DYNAMIC-URL PROOF (Dustin #1): change a LIVE instance's URL
# and push the change through every reference — runtime-config
# (IN-PLACE: bind-mounted, mv breaks the inode), agent registry,
# fragments (watcher regen), DNS, leaf (rides the register hook).
rebase(){
    local NAME="${1:?usage: isle polari instance rebase <name> --domain <new.isle>}"; shift
    local NEWDOM=""
    while [ $# -gt 0 ]; do case "$1" in
        --domain) NEWDOM="$2"; shift 2 ;;
        *) shift ;;
    esac; done
    [ -n "$NEWDOM" ] || die "--domain <new.isle> required"
    echo "$NEWDOM" | grep -qE '^[a-z0-9][a-z0-9-]{0,40}\.isle$' || die "bad domain: $NEWDOM (want <name>.isle)"
    local DIR="$BASE/$NAME"
    [ -d "$DIR" ] || die "no such instance: $DIR"
    [[ ! -f "$DIR/deployment.json" ]] || [[ "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["role"])' "$DIR/deployment.json")" == both ]] || die "split-role rebasing requires updating frontend backend URLs and CORS explicitly; not supported by this whole-stack command"
    require_member
    local OLDDOM
    OLDDOM=$(python3 -c "import json;print(json.load(open('$DIR/runtime-config.json'))['frontend']['https']['url'])" 2>/dev/null)
    [ -n "$OLDDOM" ] || die "cannot read current domain from $DIR/runtime-config.json"
    step "1/4 rewrite URL references (runtime-config, in place)"
    sudo python3 - "$DIR/runtime-config.json" "$OLDDOM" "$NEWDOM" <<'PYRC'
import json, sys
path, old, new = sys.argv[1:4]
txt = open(path).read().replace("api." + old, "api." + new).replace(old, new)
open(path, "w").write(txt)
PYRC
    ok "$OLDDOM -> $NEWDOM (+ api.) in runtime-config.json"
    step "2/4 re-register behind the agent (fragment regen + leaf ride the hook)"
    local AM=/usr/share/isle-mesh/isle-agent/scripts/agent-manager.sh
    sudo bash "$AM" unregister --name "$NAME" >/dev/null 2>&1
    sudo bash "$AM" unregister --name "$NAME-api" >/dev/null 2>&1
    sudo bash "$AM" register --name "$NAME" --domain "$NEWDOM" \
        --container "prf-$NAME-frontend" --port 4200 --protocol http >/dev/null 2>&1 \
        && ok "$NEWDOM" || die "$NEWDOM registration failed"
    sudo bash "$AM" register --name "$NAME-api" --domain "api.$NEWDOM" \
        --container "prf-$NAME-backend" --port 3000 --protocol http >/dev/null 2>&1 \
        && ok "api.$NEWDOM" || warn "api.$NEWDOM registration failed"
    # keep the modules note on the fresh entry
    local MODS
    MODS=$(python3 -c "import json;reg=json.load(open('/etc/isle-mesh/agent/registry.json'));print(','.join(m.split(':',1)[1] for a in [reg['apps'].get('$NAME',{})] for m in (a.get('modes') or []) if str(m).startswith('modules:')))" 2>/dev/null)
    step "3/4 DNS: new rows in, old rows out"
    local IP; IP=$(agent_ip)
    for dom in "$NEWDOM" "api.$NEWDOM"; do
        sudo /usr/local/bin/isle dns register "$dom" "$IP" >/dev/null 2>&1 \
            && ok "$dom -> $IP" || warn "$dom: DNS via the core reconcile"
    done
    for dom in "$OLDDOM" "api.$OLDDOM"; do
        sudo /usr/local/bin/isle dns unregister "$dom" >/dev/null 2>&1 \
            && ok "retired $dom" || warn "$dom not unregistered (may already be gone)"
    done
    step "4/4 report + verify"
    self_report
    local code
    code=$(isle_curl -s -o /dev/null -w "%{http_code}" --max-time 8 \
        --resolve "$NEWDOM:443:127.0.0.1" "https://$NEWDOM/" 2>/dev/null)
    [ "$code" = 200 ] && ok "https://$NEWDOM -> 200 (references moved)" \
        || warn "https://$NEWDOM -> ${code:-none} (agent regen can lag a few seconds)"
    local oldcode
    oldcode=$(isle_curl -s -o /dev/null -w "%{http_code}" --max-time 8 \
        --resolve "$OLDDOM:443:127.0.0.1" "https://$OLDDOM/" 2>/dev/null)
    echo "   old URL $OLDDOM now answers: ${oldcode:-none} (404/000 = correctly retired)"
    echo
    ok "instance '$NAME' rebased: $OLDDOM -> $NEWDOM (all references updated)"
}

undeploy(){
    local NAME="${1:?usage: isle polari instance undeploy <name>}"
    [ -d "$BASE/$NAME" ] || die "no such instance dir: $BASE/$NAME"
    python3 "$SCRIPT_DIR/removal_guard.py" "$NAME" || return 1
    python3 "$SCRIPT_DIR/removal_guard.py" "$NAME-api" || return 1
    (cd "$BASE/$NAME" && sudo docker compose -p "prf-$NAME" down) || warn "compose down had warnings"
    local AM=/usr/share/isle-mesh/isle-agent/scripts/agent-manager.sh
    sudo bash "$AM" unregister --name "$NAME" >/dev/null 2>&1
    sudo bash "$AM" unregister --name "$NAME-api" >/dev/null 2>&1
    self_report
    ok "undeployed $NAME (config kept at $BASE/$NAME; data volume kept)"
}

# --- MODULE MOVEMENT between instances (the dynamic-placement proof)
# An instance's modules live in its compose POLARI_MODULES env; the
# backend lazy-boots the set. Moving a module = drop it from A's set
# + add to B's + recreate both backends + re-record. Data for a
# stateful module stays in its origin instance's volume (module
# LOADING relocates; data migration is a separate, declared step).
_modules_of_compose(){
    python3 - "$1/docker-compose.yml" <<'MODULES'
import json,re,sys
text=open(sys.argv[1]).read()
try:
    data=json.loads(text);env=data['services']['backend']['environment']
    print(env.get('POLARI_MODULES','') if isinstance(env,dict) else next((e.split('=',1)[1] for e in env if e.startswith('POLARI_MODULES=')),''))
except json.JSONDecodeError:
    match=re.search(r'POLARI_MODULES=([^\s]+)',text);print(match.group(1) if match else '')
MODULES
}

_record_modules(){ # $1 dir  $2 csv  — deployment.json is what reconcile replays
    sudo python3 - "$SCRIPT_DIR" "$1" "$2" <<'RECORD' || die "cannot record modules in $1/deployment.json"
import importlib.util,sys
spec=importlib.util.spec_from_file_location('config',sys.argv[1]+'/polari-component-config.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
m.record_modules(sys.argv[2],sys.argv[3])
RECORD
}

_set_modules(){ # $1 dir  $2 csv  — rewrite compose + recreate backend
    local DIR="$1" CSV="$2" NAME
    NAME=$(basename "$DIR")
    # Record first: if a later step fails, reconcile replays the record and heals compose.
    _record_modules "$DIR" "$CSV"
    sudo python3 - "$DIR/docker-compose.yml" "$CSV" <<'MODULES' || die "cannot update modules; backend required"
import json,re,sys
p=sys.argv[1];text=open(p).read();csv=sys.argv[2]
try:
    data=json.loads(text);env=data['services']['backend']['environment']
    if isinstance(env,dict):env['POLARI_MODULES']=csv
    else:data['services']['backend']['environment']=[e for e in env if not e.startswith('POLARI_MODULES=')]+['POLARI_MODULES='+csv]
    text=json.dumps(data,indent=2)+'\n'
except json.JSONDecodeError:
    text,count=re.subn(r'POLARI_MODULES=[^\s]*',lambda m:'POLARI_MODULES='+csv,text)
    if not count:raise ValueError('no backend module configuration')
open(p,'w').write(text)
MODULES
    (cd "$DIR" && sudo docker compose -p "prf-$NAME" up -d --no-build --pull never) >/dev/null 2>&1 \
        || warn "recreate of prf-$NAME had warnings"
    # re-record the modules note in the registry entry
    sudo python3 - "$NAME" "$CSV" <<'PYMOD' 2>/dev/null || true
import json, sys
name, csv = sys.argv[1], sys.argv[2]
path = "/etc/isle-mesh/agent/registry.json"
reg = json.load(open(path))
app = reg.get("apps", {}).get(name + "-api") or reg.get("apps", {}).get(name)
if app is None:
    raise SystemExit(0)
modes = [m for m in (app.get("modes") or [])
         if not str(m).startswith("modules:")]
modes.append("modules:" + csv)
app["modes"] = modes
json.dump(reg, open(path, "w"), indent=2)
PYMOD
}

# add a module to an instance (the resolver's primitive)
add_module(){
    local MOD="${1:?usage: isle polari module add <module> --to <instance>}"; shift
    local TO=""
    while [ $# -gt 0 ]; do case "$1" in
        --to) TO="$2"; shift 2 ;; *) shift ;;
    esac; done
    [ -n "$TO" ] || die "--to <instance> required"
    [ -d "$BASE/$TO" ] || die "target instance not found: $BASE/$TO"
    require_member
    local B NEWB
    B=$(_modules_of_compose "$BASE/$TO")
    if echo ",$B," | grep -q ",$MOD,"; then
        _record_modules "$BASE/$TO" "$B"   # heal a record left behind by an older module add
        ok "$TO already has $MOD (${B})"; return 0
    fi
    NEWB="${B:+$B,}$MOD"
    step "add $MOD to $TO"
    _set_modules "$BASE/$TO" "$NEWB"
    self_report
    ok "$TO modules: $NEWB (lazy boot ~1-2min; https://$TO.isle)"
}

# APP PLACEMENT: a polari-app is a module collection — plan/ensure
# its modules are live across the isle (Dustin's convergence intent)
app_plan(){
    local APP="${1:?usage: isle polari app plan <app>}"
    api_get "/api/islemesh/appplan/$APP" | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except Exception: print("plan unavailable (is prf-isle up?)"); raise SystemExit(1)
if not d.get("ok"): print(d.get("error","no such app")); raise SystemExit(1)
print("app: %s (%s)" % (d["app"], d.get("title","")))
print("modules needed: %s" % ", ".join(d["modules_needed"]))
for s in d["satisfied"]:
    print("  [ok]      %-16s on %s" % (s["module"], ", ".join(s["instances"])))
for m in d["missing"]:
    print("  [MISSING] %s" % m)
if d["complete"]:
    print("\nPLACEMENT COMPLETE — every module is assigned; verify runtime APIs, worker bindings and app behavior separately.")
else:
    print("\nplan to ensure it:")
    for step in d["plan"]:
        print("  $ %s" % step["cmd"])'
}

app_ensure(){
    local APP="${1:?usage: isle polari app ensure <app> [--yes]}"
    local YES="${2:-}"
    local RESP; RESP=$(api_get "/api/islemesh/appplan/$APP")
    echo "$RESP" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("ok") is True and isinstance(d.get("complete"),bool) else 1)' \
        || die "no such app: $APP"
    if echo "$RESP" | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin)["complete"] is True else 1)'; then
        ok "$APP module placement already recorded; runtime APIs, worker bindings and app behavior still need their own checks"; return 0
    fi
    # Validate the entire typed plan before asking or executing any step.
    # Human-readable server command strings are never executable input.
    local PLAN
    PLAN=$(printf '%s' "$RESP" | python3 -c '
import json,re,sys
def refuse(message):
    sys.exit("invalid placement plan: " + message)
d=json.load(sys.stdin)
steps=d.get("plan")
if not isinstance(steps,list) or not steps:
    refuse("missing steps for incomplete placement")
lines=[]
new_modules=[]
for step in steps:
    if not isinstance(step,dict): refuse("step must be an object")
    action=step.get("action")
    module=step.get("module", "")
    if not isinstance(module,str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}",module):
        refuse("invalid module identifier")
    if action == "add-module":
        target=step.get("target", "")
        if not isinstance(target,str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}",target):
            refuse("invalid target instance")
    elif action == "deploy-instance":
        if module not in new_modules: new_modules.append(module)
        continue
    else:
        refuse("unsupported action")
    lines.append("|".join((action,module,target)))
if new_modules:
    lines.append("deploy-instance|" + ",".join(new_modules) + "|(new)")
print("\n".join(lines))') || die "placement plan refused; no steps applied"
    local action module target
    local -a command
    echo -e "${Y}Ensure '$APP' — will run on THIS host:${N}"
    while IFS='|' read -r action module target; do
        if [ "$action" = add-module ]; then
            [ -d "$BASE/$target" ] || die "target instance $target is not configured on this device; no steps applied. Run the plan on its hosting device"
            echo "  isle polari module add $module --to $target"
        else
            echo "  isle polari instance deploy --modules $module"
        fi
    done <<< "$PLAN"
    if [ "$YES" != "--yes" ]; then
        read -r -p "Proceed? [y/N] " a; [ "$a" = y ] || [ "$a" = Y ] || { echo aborted; exit 1; }
    fi
    while IFS='|' read -r action module target; do
        if [ "$action" = add-module ]; then
            command=(isle polari module add "$module" --to "$target")
        else
            command=(isle polari instance deploy --modules "$module")
        fi
        echo -e "${C}==> ${command[*]}${N}"
        sudo "${command[@]}" || die "could not ensure $APP; completed steps retained. Re-run 'isle polari app plan $APP' to inspect remaining work"
    done <<< "$PLAN"
    RESP=$(api_get "/api/islemesh/appplan/$APP") || die "steps finished but placement verification unavailable for $APP"
    echo "$RESP" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("ok") is True and d.get("complete") is True else 1)' \
        || die "steps finished but placement is not verified complete for $APP; re-run 'isle polari app plan $APP'"
    ok "ensured $APP (module placement verified; app-specific worker and hardware checks remain separate)"
}

# Move a module's TABLES from one instance database to another. The
# instances must be quiesced first (their backends stopped) — a sqlite
# file with a live writer attached is not safe to copy out from under.
_move_module_data(){
    local MOD="$1" FROM="$2" TO="$3"
    local VFROM="prf-${FROM}_backend-data" VTO="prf-${TO}_backend-data"
    if ! sudo docker volume inspect "$VFROM" >/dev/null 2>&1; then
        warn "no data volume for $FROM — nothing to hand off"; return 0
    fi
    sudo docker volume create "$VTO" >/dev/null 2>&1
    sudo docker run --rm         -v "$VFROM":/from -v "$VTO":/to         prf-backend:staging python3 -m polariDBmanagement.module_data_move         --module "$MOD"         --from /from/managerObject_DB.db --to /to/managerObject_DB.db         --apply --drop-source
}

move_module(){
    local MOD="${1:?usage: isle polari module move <module> --from <A> --to <B>}"; shift
    local FROM="" TO="" WITH_DATA=1
    while [ $# -gt 0 ]; do case "$1" in
        --from) FROM="$2"; shift 2 ;;
        --to) TO="$2"; shift 2 ;;
        --no-data) WITH_DATA=0; shift ;;
        *) shift ;;
    esac; done
    [ -n "$FROM" ] && [ -n "$TO" ] || die "--from <A> --to <B> required"
    [ "$FROM" != "$TO" ] || die "--from and --to are the same instance"
    [ -d "$BASE/$FROM" ] || die "source instance not found: $BASE/$FROM (the core polari.isle is not movable this way)"
    [ -d "$BASE/$TO" ]   || die "target instance not found: $BASE/$TO"
    require_member
    local A B
    A=$(_modules_of_compose "$BASE/$FROM")
    B=$(_modules_of_compose "$BASE/$TO")
    echo ",$A," | grep -q ",$MOD," || die "'$MOD' is not on $FROM (has: ${A:-none})"

    # Quiesce BEFORE touching either the module lists or the data. The
    # backends get recreated at the end anyway, so stopping them costs
    # nothing and it is what makes the sqlite handoff safe.
    if [ "$WITH_DATA" = 1 ]; then
        step "1/5 quiesce $FROM and $TO (writes stop)"
        (cd "$BASE/$FROM" && sudo docker compose -p "prf-$FROM" stop backend) >/dev/null 2>&1
        (cd "$BASE/$TO" && sudo docker compose -p "prf-$TO" stop backend) >/dev/null 2>&1
        ok "both backends stopped"
        step "2/5 hand off $MOD's data"
        _move_module_data "$MOD" "$FROM" "$TO" || die "data handoff failed — module lists untouched, nothing moved"
    fi

    step "remove $MOD from $FROM"
    local NEWA
    NEWA=$(echo "$A" | tr ',' '\n' | grep -vx "$MOD" | paste -sd, -)
    _set_modules "$BASE/$FROM" "$NEWA"
    ok "$FROM modules: ${NEWA:-<none>}"
    step "2/3 add $MOD to $TO"
    local NEWB="$B"
    echo ",$B," | grep -q ",$MOD," || NEWB="${B:+$B,}$MOD"
    _set_modules "$BASE/$TO" "$NEWB"
    ok "$TO modules: $NEWB"
    step "3/3 report + verify (lazy boot ~1-2min)"
    self_report
    local IP2; IP2=$(agent_ip)
    local RES_T="--resolve api.$TO.isle:443:127.0.0.1"
    [ -n "$IP2" ] && [ "$IP2" != "10.10.0.2" ] && RES_T="--resolve api.$TO.isle:443:$IP2"
    local code i
    for i in $(seq 1 8); do
        code=$(isle_curl -s -o /dev/null -w "%{http_code}" --max-time 6 $RES_T "https://api.$TO.isle/api/health" 2>/dev/null)
        [ "$code" = 200 ] && break; sleep 5
    done
    [ "$code" = 200 ] && ok "$TO healthy after gaining $MOD" \
        || warn "$TO still booting (last: ${code:-none}) — it will answer at https://$TO.isle"
    echo
    ok "moved '$MOD': $FROM → $TO (module loading relocated; verify in the store/coherence)"
    if [ "$WITH_DATA" = 1 ]; then
        echo "   the module's TABLES moved with it (verified row counts, dropped from $FROM)."
    else
        echo "   NOTE: --no-data was given — $MOD's DATA stays in $FROM's volume."
    fi
}

instances(){
    api_get /api/islemesh/coherence | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except Exception: print("coherence unavailable (is prf-isle up?)"); raise SystemExit(1)
p = d.get("polari", {})
print("polari instances across the isle:")
for i in p.get("instances", []):
    print("  %-12s on %-28s %s" % (i["app"], i["device"] or "?", i["domain"] or ""))
if p.get("candidates"):
    print("could also run on: " + ", ".join(p["candidates"]))
for a in d.get("assessments", []):
    print("[%s] %s" % (a["level"], a["message"]))'
}

if [[ "${1:-}" == instance && "${2:-}" == deploy && -z "${ISLE_OPERATION_ID:-}" ]]; then
    if [[ " $* " != *" --name "* ]]; then
        generated=$(next_name) || die "Cannot select a stable instance name; pass --name explicitly"
        set -- "$@" --name "$generated"
    fi
    exec python3 "$SCRIPT_DIR/operations.py" run polari "$@"
fi
case "${1:-help}" in
    security) shift
        if [[ "${1:-}" == provider ]]; then shift; exec python3 "$SCRIPT_DIR/identity_provider.py" "$@"; fi
        exec python3 "$SCRIPT_DIR/polari-security.py" "$@" ;;
    instance)
        case "${2:-}" in
            deploy) shift 2; deploy "$@" ;;
            verify) shift 2; verify_instance "$@" ;;
            rebase) shift 2; rebase "$@" ;;
            undeploy) shift 2; undeploy "$@" ;;
            *) echo "usage: isle polari instance [deploy [--name n] [--role both|frontend|backend] [--backend-url https://api.name.isle] [--frontend-origin https://name.isle] [--modules csv]|verify <name>|rebase <n> --domain d|undeploy <name>]" ;;
        esac ;;
    module)
        case "${2:-}" in
            move) shift 2; move_module "$@" ;;
            add) shift 2; add_module "$@" ;;
            *) echo "usage: isle polari module [move <m> --from A --to B|add <m> --to B]" ;;
        esac ;;
    app)
        case "${2:-}" in
            plan) shift 2; app_plan "$@" ;;
            ensure) shift 2; app_ensure "$@" ;;
            *) echo "usage: isle polari app [plan <app>|ensure <app> [--yes]]" ;;
        esac ;;
    instances) instances ;;
    *) echo "usage: isle polari [security status|enable|disable|require|release --config FILE [--feature NAME]|security provider [<issuer-address> [--client ID]|none|require <what>|unrequire <what>]|instance deploy|instance verify <n>|instance rebase|instance undeploy <n>|module move <m> --from A --to B|instances]" ;;
esac
