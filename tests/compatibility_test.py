"""Keep the published matrix complete against the documented S3 model."""

import re
from collections import Counter
from pathlib import Path

from botocore.session import get_session

matrix = Path("COMPATIBILITY.md").read_text()
rows = re.findall(r"^\| (\w+) \| (Core|Partial|No) \| .+ \|$", matrix, re.MULTILINE)
names = Counter(name for name, _ in rows)
expected = set(get_session().get_service_model("s3").operation_names)
assert names.keys() == expected, (expected - names.keys(), names.keys() - expected)
assert all(n == 1 for n in names.values()), names.most_common(3)
print(f"S3 matrix: {len(names)} operations", dict(Counter(status for _, status in rows)))
