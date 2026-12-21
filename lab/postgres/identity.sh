#!/bin/bash
# Identity on PostgreSQL 15 and later. ULP 6.0.24 vendors xorm v1.0.3, whose
# PostgreSQL column lookup appends "AND s.table_schema = $2" with no leading
# space. The query then reads "$1AND", which PostgreSQL 15+ rejects. xorm
# v1.0.5 added the space. Move it, keeping the string's length, in this
# container's copy of the binary only, then run the usual launcher.
set -euo pipefail
bin=/usr/sbin/ulp-go-app
original=b989a60dc1ef482389daba728a4fa819566474f5634ae8d11a41e57a39749f0b
patched=a580550febf2ac7813783f3c9f2afe1172a5351ed34f85d1fdacf455d4a0e698
case "$(sha256sum "$bin" | cut -d' ' -f1)" in
    "$patched") ;;
    "$original")
        python3 -I - "$bin" "$patched" <<'PY'
import hashlib, os, sys
path, want = sys.argv[1], sys.argv[2]
data = open(path, "rb").read()
old, new = b"AND s.table_schema = $2", b" AND s.table_schema =$2"
assert len(old) == len(new) and data.count(old) == 1
data = data.replace(old, new)
assert hashlib.sha256(data).hexdigest() == want
stat = os.stat(path)
temp = path + ".patched"
with open(temp, "wb") as f:
    f.write(data)
os.chown(temp, stat.st_uid, stat.st_gid)
os.chmod(temp, stat.st_mode & 0o7777)
os.replace(temp, path)
PY
        echo "Patched ULP's xorm column lookup for PostgreSQL 15 and later"
        ;;
    *) echo "Unexpected ULP binary. Recheck the xorm fragment before patching." >&2; exit 1 ;;
esac
exec /bin/bash /lab/start.sh
