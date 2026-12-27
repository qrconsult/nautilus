#!/usr/bin/env python3
with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'rb') as f:
    c = f.read()

# The new verbose_name and verbose_name_plural with proper Cyrillic
new717 = b"        verbose_name = '\xd0\x9f\xd0\xb0\xd1\x80\xd0\xb0\xd0\xbc\xd0\xb5\xd1\x82\xd1\x80\xd1\x8b \xd1\x81\xd1\x82\xd1\x80\xd0\xb0\xd1\x82\xd0\xb5\xd0\xb3\xd0\xb8\xd0\xb8'"
new718 = b"        verbose_name_plural = '\xd0\x9f\xd0\xb0\xd1\x80\xd0\xb0\xd0\xbc\xd0\xb5\xd1\x82\xd1\x80\xd1\x8b \xd1\x81\xd1\x82\xd1\x80\xd0\xb0\xd1\x82\xd0\xb5\xd0\xb3\xd0\xb8\xd0\xb8'"

# Find the exact positions of the old lines
# Search for the verbose_name line with the old content
idx717 = c.find(b"        verbose_name = '\\xd0\x9e")
if idx717 >= 0:
    # Find the end of line (carriage return)
    idx_end717 = c.find(b'\r', idx717)
    c = c[:idx717] + new717 + c[idx_end717+1:]
    print(f'Replaced line 717 at position {idx717}')
else:
    print('Line 717 pattern not found')

idx718 = c.find(b"        verbose_name_plural")
if idx718 >= 0:
    idx_end718 = c.find(b'\r', idx718)
    c = c[:idx718] + new718 + c[idx_end718+1:]
    print(f'Replaced line 718 at position {idx718}')
else:
    print('Line 718 pattern not found')

with open(r'D:\qrconsult_backup\nautilus\apps\strategies\models.py', 'wb') as f:
    f.write(c)

print('Done')