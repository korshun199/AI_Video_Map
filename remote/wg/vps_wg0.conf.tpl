# Шаблон WireGuard для VPS (Финляндия, белый IP).
# Чистая маршрутизация wg0 между OPi5 (10.77.0.2) и ПК пилота (10.77.0.3).
# Ключи подставляются локально скриптом remote/wg/gen_configs.py в tmp/wg_secrets/.

[Interface]
Address = 10.77.0.1/24
ListenPort = {LISTEN_PORT}
PrivateKey = {VPS_PRIVATE_KEY}
MTU = {MTU}
# Включаем пересылку IPv4 только внутри туннеля wg0 (без NAT в интернет).
PostUp = sysctl -w net.ipv4.ip_forward=1
PostUp = iptables -A FORWARD -i %i -o %i -j ACCEPT
PostDown = iptables -D FORWARD -i %i -o %i -j ACCEPT

# Бортовой компьютер Orange Pi 5 (LTE-модем)
[Peer]
PublicKey = {OPI5_PUBLIC_KEY}
AllowedIPs = 10.77.0.2/32

# Ноутбук пилота
[Peer]
PublicKey = {PC_PUBLIC_KEY}
AllowedIPs = 10.77.0.3/32
