import subprocess
import tempfile

from s3 import server

with tempfile.TemporaryDirectory() as data, server(data) as (_, url):
    subprocess.run(["node", "tests/js/aws.mjs", url], check=True, timeout=45)
