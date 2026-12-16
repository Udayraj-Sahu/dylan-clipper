"""Sleep until the queued reel's slot if it is still ahead (the render starts ~50 min early
because GitHub often starts scheduled runs late). Late runs post at once."""
import datetime as dt
import glob
import json
import os
import time

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
now = dt.datetime.now(IST)
best = None
for p in glob.glob(os.path.join(ROOT, "queue", "*", "post.json")):
    m = json.load(open(p))
    t = dt.datetime.strptime(f"{m['publish_date']} {m['publish_time']}", "%Y-%m-%d %H:%M").replace(tzinfo=IST)
    wait = (t - now).total_seconds()
    if 0 < wait <= 150 * 60 and (best is None or wait < best):
        best = wait
if best:
    print(f"Waiting {best / 60:.1f} min for the slot")
    time.sleep(best + 20)
else:
    print("Nothing ahead; publishing whatever is due now.")
