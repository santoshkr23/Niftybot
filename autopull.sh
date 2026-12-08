#!/bin/bash
# Pull new code from GitHub every 30 minutes (cron) and restart the bot only when something changed.
# Install once on the VPS:
#   chmod +x /root/nifty-bot/autopull.sh
#   (crontab -l 2>/dev/null; echo "*/30 * * * * /root/nifty-bot/autopull.sh") | crontab -
# Log: /root/nifty-bot-autopull.log
cd /root/nifty-bot || exit 1
git fetch -q origin main || exit 1
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
    if git pull -q --ff-only origin main; then
        systemctl restart nifty-bot
        echo "$(date '+%F %T') updated to $(git rev-parse --short HEAD), bot restarted" >> /root/nifty-bot-autopull.log
    else
        echo "$(date '+%F %T') git pull failed (local changes on the VPS?)" >> /root/nifty-bot-autopull.log
    fi
fi
