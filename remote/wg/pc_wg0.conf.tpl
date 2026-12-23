# Шаблон WireGuard для ноутбука пилота (ПК).
# AllowedIPs = 10.77.0.0/24 — не перехватывает обычный интернет ноутбука.

[Interface]
Address = 10.77.0.3/24
PrivateKey = {PC_PRIVATE_KEY}
MTU = {MTU}

[Peer]
PublicKey = {VPS_PUBLIC_KEY}
Endpoint = {VPS_ENDPOINT}
AllowedIPs = 10.77.0.0/24
PersistentKeepalive = {KEEPALIVE}
