#!/usr/bin/env python3
with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'rb') as f:
    c = f.read()

# Replace the problematic lines
# Line 717: verbose_name with \\u sequences -> proper Cyrillic
old717 = b"        verbose_name = '\\u041e\\u0441\\u0442\\u043e\\u0431\\u043e\\u043a\\u0430\\u0435 \\u00f2\\u044\\u043f\\u0438'"
new717 = b"        verbose_name = '\\xd0\x9f\xd0\xb0\xd1\x80\xd0\xb0\xd0\xbc\xd0\xb5\xd1\x82\xd1\x80\xd1\x8b \xd1\x81\xd1\x82\xd1\x80\xd0\xb0\xd1\x82\xd0\xb5\xd0\xb3\xd0\xb8\xd0\xb8'"

# Line 718: verbose_name_plural
old718 = b"        verbose_name_plural = '\\u041e\\u0441\\u0442\\u043e\\u0431\\u043e\\u043a\\u0430\\u0435 \\u00f2\\u044f\\u0440\\u044\\u043f\\u0438'"
new718 = b"        verbose_name_plural = '\\xd0\x9f\xd0\xb0\xd1\x80\xd0\xb0\xd0\xbc\xd0\xb5\xd1\x82\xd1\x80\xd1\x8b \xd1\x81\xd1\x82\xd1\x80\xd0\xb0\xd1\x82\xd0\xb5\xd0\xb3\xd0\xb8\xd0\xb8'"

c = c.replace(old717, new717)
c = c.replace(old718, new718)

with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'wb') as f:
    f.write(c)

print('Fixed lines 717 and 718')