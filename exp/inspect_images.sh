#!/usr/bin/env bash
#
# inspect_images.sh -- pull the iContinuum microservice images and extract
# everything needed to write correct Kubernetes manifests and point Locust
# at the right endpoint.
#
# Run on your laptop/WSL (anywhere with Docker) or on the master VM.
# Images are small (~78 MB each), so this is quick.
#
#   chmod +x inspect_images.sh && ./inspect_images.sh 2>&1 | tee image_report.txt
#
# Then send image_report.txt back.

set -uo pipefail

IMAGES=(
  "negin67/m1:v9"
  "negin67/m2:v8"
  "negin67/m3-ssd:v8"
  "negin67/m4:v9"
  "negin67/db:v9"
)

echo "############ AVAILABLE TAGS ############"
# Confirms whether v9 exists for m2/m3-ssd, which the Hub descriptions imply
# it may not. If it does, prefer it -- see the MTU note.
for repo in m1 m2 m3-ssd m4 db; do
  echo "--- negin67/$repo ---"
  curl -s "https://hub.docker.com/v2/repositories/negin67/$repo/tags?page_size=50" \
    | python3 -c "
import json,sys
try:
    d=json.load(sys.stdin)
    for t in d.get('results',[]):
        size=t.get('full_size') or 0
        print(f\"  {t['name']:<12} {size/1e6:8.1f} MB   {t.get('last_updated','')[:10]}\")
except Exception as e:
    print('  (could not read tags:', e, ')')
"
done

for img in "${IMAGES[@]}"; do
  echo
  echo "############################################################"
  echo "###  $img"
  echo "############################################################"

  if ! docker pull "$img" >/dev/null 2>&1; then
    echo "  !! PULL FAILED -- tag may not exist"
    continue
  fi

  echo "--- ports / env / entrypoint ---"
  docker inspect "$img" --format '{{json .Config}}' | python3 -c "
import json,sys
c=json.load(sys.stdin)
print('  ExposedPorts:', list((c.get('ExposedPorts') or {}).keys()))
print('  Entrypoint  :', c.get('Entrypoint'))
print('  Cmd         :', c.get('Cmd'))
print('  WorkingDir  :', c.get('WorkingDir'))
print('  Env:')
for e in c.get('Env') or []:
    # PATH is noise; everything else may be chain wiring
    if not e.startswith('PATH='):
        print('    ', e)
"

  echo "--- app files ---"
  docker run --rm --entrypoint sh "$img" -c \
    'find / -maxdepth 3 -name "*.py" -not -path "*/site-packages/*" \
        -not -path "/usr/lib/*" -not -path "/proc/*" 2>/dev/null | head -20' \
    2>/dev/null || echo "  (could not list)"

  echo "--- routes, ports, next-hop wiring ---"
  # The four things that decide the manifests and the locustfile:
  #   @app.route(...)     the HTTP path to POST to
  #   request.files / request.data / json   the payload format
  #   app.run(port=...)   the real listening port
  #   os.environ / http://  how each stage finds the next one
  docker run --rm --entrypoint sh "$img" -c '
    for f in $(find / -maxdepth 3 -name "*.py" -not -path "*/site-packages/*" \
                    -not -path "/usr/lib/*" -not -path "/proc/*" 2>/dev/null | head -10); do
      echo "===== $f ====="
      grep -nE "@app.route|app.run|request\.(files|data|json|form)|os\.environ|getenv|http://|requests\.post|urllib" "$f" 2>/dev/null | head -30
    done
  ' 2>/dev/null || echo "  (could not read source)"
done

echo
echo "############################################################"
echo "Done. Send image_report.txt back."
echo "Key things it should reveal:"
echo "  1. the listening port of each stage"
echo "  2. m1's route path + payload format  -> ENTRY_PATH / FIELD_NAME"
echo "  3. the env var each stage uses to find the next -> Service wiring"
echo "  4. whether v9 exists for m2 and m3-ssd"
echo "############################################################"
