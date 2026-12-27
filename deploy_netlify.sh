#!/bin/zsh
set -euo pipefail
export PATH="/Users/om/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
cd /Users/om/nse_dib_website_1yr
source /Users/om/.config/dib/netlify.env

# Refresh data (no-op if already up to date)
python3 - <<'PY'
import sys, os
sys.path.insert(0, '.')
import dib_engine as eng
conn = eng.connect()
eng.init_schema(conn)
res = eng.catch_up(conn, progress=print)
print('catch_up:', res)
conn.close()
PY

# Build a clean deploy folder (no db/git)
rm -rf /tmp/dib_netlify_deploy
mkdir -p /tmp/dib_netlify_deploy/data
cp static/index.html /tmp/dib_netlify_deploy/index.html
cp static/app.js static/styles.css static/data.js /tmp/dib_netlify_deploy/
cp data/data.json data/last_build.json /tmp/dib_netlify_deploy/data/

# Deploy static site to Netlify
npx --yes netlify-cli deploy --dir=/tmp/dib_netlify_deploy --prod --auth "$NETLIFY_AUTH_TOKEN" --site "$NETLIFY_SITE_ID" --message "Auto DIB update $(date '+%Y-%m-%d %H:%M:%S %Z')"
