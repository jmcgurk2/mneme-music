# HTTPS options

Mneme serves **plain HTTP by default** on `MNEME_PORT` (8770), with no certificates to manage, the way Jellyfin and Navidrome do. That's fine on a home network. Sign-in cookies are marked HTTPS-only automatically whenever a request arrives over HTTPS.

What plain HTTP gives up: phones only offer a full app install (offline use, lock-screen controls) over HTTPS, and sign-in sessions cross the network unencrypted.

To get HTTPS, pick one:

## 1. Your own reverse proxy (most people who already run one)

Point Caddy, Traefik, nginx, Nginx Proxy Manager or similar at `http://<host>:8770`, and make sure it sends `X-Forwarded-Proto: https`; most do by default. Mneme needs nothing else.

## 2. Let's Encrypt for a private name (needs a domain; planned)

A name like `mneme.example.com`, resolving to the home address only, with a certificate obtained through a DNS challenge. No device setup and automatic renewals. Not built in yet.

## 3. The built-in local certificate authority (profile `https-local-ca`)

Caddy in the stack, with certificates from Mneme's own root. You install that root on every device, which is the certificate management option 1 and option 2 avoid.

The root is **name-constrained**: devices that trust it accept it only for `*.home.arpa` and your network (192.168.1.0/24 unless you set `MNEME_CA_NETWORK`). A certificate signed by it for any other site is rejected, so the root can't be used to impersonate your bank or Google. (Tested: a leaf for `www.google.com` fails with "permitted subtree violation".) Set `MNEME_CA_NETWORK` (e.g. `192.168.1.0/255.255.255.0`) when you run `scripts/make-local-ca.sh`.

### On the server, once

1. In the Mneme folder, run `scripts/make-local-ca.sh`. This writes `ca/maestro-root.crt` (public) and `ca/maestro-root.key` (private, mode 600). The `ca/` folder sits outside `data/`, so the app container never sees the key. Run again, the script refuses to overwrite.
2. **Back up the key** somewhere safe, such as a password manager (both `ca/maestro-root.key` and the `.crt`). If they're lost, every device has to install a new root.
3. Add a local DNS record for `mneme.home.arpa` pointing at the server, in your router or DNS server.
4. Set `MNEME_HOSTNAME` and `MNEME_IP` in `.env`, then `docker compose --profile https-local-ca up -d --build`. Caddy listens on 443.

### On each device

Copy `ca/maestro-root.crt` (never the `.key`) to each device, by AirDrop, email or a USB stick.

**iPhone or iPad**
1. Open the certificate file on the device, and allow the profile download.
2. In Settings, tap "Profile Downloaded", then Install.
3. Go to Settings → General → About → Certificate Trust Settings, and turn on full trust for "Mneme home root".
4. Open `https://mneme.home.arpa`, then Share → Add to Home Screen.

**Android (including the Galaxy Fold)**
1. Copy the certificate file to the device.
2. Go to Settings → Security → Encryption & credentials → Install a certificate → CA certificate, and pick the file. The menu names vary by maker.
3. Open `https://mneme.home.arpa` in Chrome, then menu → Install app.

**Mac**
1. Open the certificate file. Keychain Access adds it.
2. Open "Mneme home root", then set Trust → When using this certificate: Always Trust.

### Lifetimes and changes

- The root is valid for 10 years. Caddy renews the site certificate automatically, so there's nothing to renew by hand.
- To retire the root: remove it from each device, delete `ca/`, and repeat the steps above.
- If Mneme moves to another network, the IP constraint no longer matches. Names under `home.arpa` keep working; or make a new root.
