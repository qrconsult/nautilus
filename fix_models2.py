#!/usr/bin/env python3
import re

with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'rb') as f:
    c = f.read()

# Replace all \\uXXXX sequences with actual characters
def replace_unicode_escape(match):
    code = int(match.group(1), 16)
    return chr(code)

# This pattern matches \\uXXXX (literal backslash-u followed by 4 hex digits)
# We need to replace these with actual Unicode characters
fixed = re.sub(rb'\\\\u([0-9a-fA-F]{4})', lambda m: chr(int(m.group(1), 16)), c)

with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'wb') as f:
    f.write(fixed)

print('All \\uXXXX sequences replaced')
print(f'File size: {len(fixed)} bytes')