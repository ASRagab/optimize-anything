#!/usr/bin/env bash
exec python3 -c '
from math import exp
from sys import stdin
import json

length = len(json.load(stdin)["candidate"])
score = round(1 - exp(-length / 100), 4)
print(json.dumps(dict(score=score, length=length)))
'
