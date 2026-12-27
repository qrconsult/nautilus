#!/usr/bin/env python3
import sys
with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'rb') as f:
    c = f.read()
idx = c.find(b'\u041e')
print('Found at:', idx if idx >= 0 else 'NOT FOUND')
if idx >= 0:
    print('Context:', repr(c[idx:idx+60]))