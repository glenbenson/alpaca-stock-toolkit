// PM2 settings for Stock Hub.  Start with:  pm2 start ecosystem.config.js
// If Python lives somewhere else on this PC, change "interpreter" below
// (find it with:  py -c "import sys; print(sys.executable)" ).
module.exports = {
  apps: [{
    name: "stockhub",
    script: "stock_hub.py",
    args: "--no-browser --host 0.0.0.0",
    cwd: "F:\\claude\\alpaca",
    interpreter: "C:\\Users\\glen\\AppData\\Local\\Programs\\Python\\Python313\\python.exe",
    autorestart: true,
    max_restarts: 10,
    restart_delay: 5000,
    env: { PYTHONUNBUFFERED: "1", PYTHONIOENCODING: "utf-8" },
  }],
};
