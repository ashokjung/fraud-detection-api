#!/usr/bin/env bash
# Scan the project with a local SonarQube, wait for the quality gate and list the open issues.
# Uses SONAR_TOKEN if it is set. Otherwise it creates a token for this run as SONAR_USER / SONAR_PASSWORD.
set -euo pipefail
cd "$(dirname "$0")/.."

url="http://127.0.0.1:${SONAR_PORT:-9001}"
compose=(docker compose -f compose.sonar.yml)

if [[ ! -f reports/coverage.xml ]]; then
  echo "reports/coverage.xml is missing: run 'make coverage' first." >&2
  exit 1
fi

"${compose[@]}" up -d sonarqube
echo "Waiting for SonarQube at $url"
for _ in $(seq 90); do
  if curl -fs "$url/api/system/status" 2>/dev/null | grep -q '"status":"UP"'; then ready=1; break; fi
  sleep 2
done
if [[ -z "${ready:-}" ]]; then
  echo "SonarQube did not start. See: ${compose[*]} logs sonarqube" >&2
  exit 1
fi

if [[ -z "${SONAR_TOKEN:-}" ]]; then
  login="${SONAR_USER:-admin}:${SONAR_PASSWORD:-admin}"
  name="scan-$(date +%s)-$$"
  SONAR_TOKEN=$(curl -fsS -u "$login" -X POST "$url/api/user_tokens/generate" --data-urlencode "name=$name" |
    python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')
  trap 'curl -fsS -u "$login" -X POST "$url/api/user_tokens/revoke" --data-urlencode "name=$name"' EXIT
fi
export SONAR_TOKEN

result=0
if command -v sonar-scanner > /dev/null; then # much faster than the image on Apple silicon, which is amd64 only
  scanner=(env "SONAR_HOST_URL=$url" sonar-scanner)
else
  scanner=("${compose[@]}" run --rm -T scanner)
fi
"${scanner[@]}" -Dsonar.qualitygate.wait=true "$@" > reports/sonar.log 2>&1 || result=$?
grep -E 'WARN|ERROR|QUALITY GATE|ANALYSIS SUCCESSFUL' reports/sonar.log || true

get() { curl -fsS -H "Authorization: Bearer $SONAR_TOKEN" "$url/api/$1"; }
get "issues/search?components=fraud-detection-api&resolved=false&ps=500" > reports/sonar-issues.json
get "hotspots/search?project=fraud-detection-api&status=TO_REVIEW&ps=500" > reports/sonar-hotspots.json
python3 - <<'PY'
import json

issues = json.load(open("reports/sonar-issues.json"))["issues"]
hotspots = json.load(open("reports/sonar-hotspots.json"))["hotspots"]
for kind, items in (("issue", issues), ("hotspot", hotspots)):
    for i in items:
        rule = i.get("rule") or i.get("ruleKey")
        level = i.get("severity") or i.get("vulnerabilityProbability")
        print(f"{kind} {level} {i['component'].split(':', 1)[1]}:{i.get('line', '-')} {rule} {i['message']}")
print(f"{len(issues)} open issues, {len(hotspots)} hotspots to review: {'none' if not issues + hotspots else 'see above'}")
PY
exit "$result"
