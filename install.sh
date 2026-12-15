#!/bin/bash
# Run on the VPS as root:  bash install.sh
set -e
cd /root/nifty-bot
apt update && apt install -y python3 python3-venv fonts-dejavu-core
timedatectl set-timezone Asia/Kolkata
python3 -m venv venv
venv/bin/pip install -r requirements.txt
[ -f nifty-bot.env ] || cp nifty-bot.env.example nifty-bot.env
cp nifty-bot.service /etc/systemd/system/
systemctl stop nifty 2>/dev/null || true; systemctl disable nifty 2>/dev/null || true   # old v1 bot
systemctl daemon-reload
systemctl enable nifty-bot
command -v ufw >/dev/null && ufw allow 8080/tcp && ufw allow 8443/tcp || true
echo "Now edit /root/nifty-bot/nifty-bot.env, then run: systemctl restart nifty-bot"
