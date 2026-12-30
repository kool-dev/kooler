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
roadmap = Path("ROADMAP.md").read_text()
audit = roadmap.split("## Partial operation audit\n", 1)[1].split(
    "## Verification checklist", 1
)[0]
reviewed = Counter()
for section in audit.split("\n### ")[1:]:
    heading, table = section.split("\n", 1)
    operations = [
        name
        for cell in re.findall(r"^\| [^|\n]+ \| ([^|\n]+) \|", table, re.MULTILINE)
        for name in re.findall(r"`(\w+)`", cell)
    ]
    assert heading.endswith(f"({len(operations)})"), heading
    reviewed.update(operations)
partial = Counter(name for name, status in rows if status == "Partial")
assert reviewed == partial, (partial - reviewed, reviewed - partial)
print(f"Roadmap: {len(reviewed)} partial operations classified once each")
print(
    f"S3 matrix: {len(names)} operations", dict(Counter(status for _, status in rows))
)
