# Шаблон WireGuard для Orange Pi 5 (борт дрона).
# ВАЖНО: AllowedIPs = 10.77.0.0/24 — маршрутизируется ТОЛЬКО сеть управления!
# Wi-Fi SSH (192.168.20.109), Ethernet end1 и остальной трафик не затрагиваются.

[Interface]
Address = 10.77.0.2/24
PrivateKey = {OPI5_PRIVATE_KEY}
MTU = {MTU}

[Peer]
PublicKey = {VPS_PUBLIC_KEY}
Endpoint = {VPS_ENDPOINT}
AllowedIPs = 10.77.0.0/24
# Держим NAT мобильного оператора открытым (секунды).
PersistentKeepalive = {KEEPALIVE}
