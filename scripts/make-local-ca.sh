#!/bin/sh
# Create Mneme's local root certificate authority, once, on the server.
#
# The root is NAME-CONSTRAINED: devices that trust it will only accept it for
# *.home.arpa and your network (MNEME_CA_NETWORK, default 192.168.1.0/24). If the key ever leaked, it could
# not be used to impersonate any other site to the phones that trust it.
#
# Usage: MNEME_CA_NETWORK=192.168.1.0/255.255.255.0 scripts/make-local-ca.sh [output-dir]   (default ./ca, kept outside ./data so the app container never sees the key)
# Then install <output-dir>/maestro-root.crt on each phone, tablet and Mac.
set -eu

OUT="${1:-./ca}"
DAYS=3650
NET="${MNEME_CA_NETWORK:-192.168.1.0/255.255.255.0}"
mkdir -p "$OUT"
if [ -f "$OUT/maestro-root.key" ]; then
  echo "A root already exists in $OUT; refusing to overwrite (devices trust it)." >&2
  exit 1
fi
umask 077

cat > "$OUT/root.cnf" <<EOF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = Mneme home root
O = Mneme (home network)
[ext]
basicConstraints = critical, CA:TRUE, pathlen:1
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
nameConstraints = critical, permitted;DNS:home.arpa, permitted;DNS:.home.arpa, permitted;IP:$NET
EOF

openssl ecparam -name prime256v1 -genkey -noout -out "$OUT/maestro-root.key"
openssl req -new -x509 -sha256 -days "$DAYS" -key "$OUT/maestro-root.key" \
  -config "$OUT/root.cnf" -out "$OUT/maestro-root.crt"
rm "$OUT/root.cnf"
chmod 600 "$OUT/maestro-root.key"
chmod 644 "$OUT/maestro-root.crt"
echo "Root created: $OUT/maestro-root.crt (valid $DAYS days)"
openssl x509 -in "$OUT/maestro-root.crt" -noout -fingerprint -sha256
