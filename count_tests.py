import os
import sys
import django

os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
sys.path.insert(0, 'D:\\qrconsult_backup\\nautilus')
django.setup()

from django.test import runner

# Discover all test files
test_dir = 'D:\\qrconsult_backup\\nautilus\\apps'
import subprocess

# Run pytest on each test file in strategies
import re

test_files = []
for root, dirs, files in os.walk('apps/strategies'):
    for f in files:
        if f.startswith('tests_') and f.endswith('.py'):
            test_files.append(os.path.join(root, f))

print(f"Found {len(test_files)} test files in strategies:")
for tf in sorted(test_files):
    result = subprocess.run(
        ['python', '-m', 'pytest', tf, '--tb=short', '-q'],
        capture_output=True, text=True, cwd='D:\\qrconsult_backup\\nautilus'
    )
    # Parse the count from output
    output = result.stdout + result.stderr
    # Look for "X passed" or "X failed"
    match = re.search(r'(\d+)\s+passed', output)
    count = match.group(1) if match else '?'
    print(f"  {os.path.basename(tf)}: {count} passed")

print()
# Also check execution tests
exec_test_files = []
for root, dirs, files in os.walk('apps/execution'):
    for f in files:
        if f.startswith('tests_') and f.endswith('.py'):
            exec_test_files.append(os.path.join(root, f))

print(f"\nFound {len(exec_test_files)} test files in execution:")
for tf in sorted(exec_test_files):
    result = subprocess.run(
        ['python', '-m', 'pytest', tf, '--tb=short', '-q'],
        capture_output=True, text=True, cwd='D:\\qrconsult_backup\\nautilus'
    )
    output = result.stdout + result.stderr
    match = re.search(r'(\d+)\s+passed', output)
    count = match.group(1) if match else '?'
    print(f"  {os.path.basename(tf)}: {count} passed")

print()
# Check accounts
acc_test_files = []
for root, dirs, files in os.walk('apps/accounts'):
    for f in files:
        if f.startswith('tests_') and f.endswith('.py'):
            acc_test_files.append(os.path.join(root, f))

print(f"\nFound {len(acc_test_files)} test files in accounts:")
for tf in sorted(acc_test_files):
    result = subprocess.run(
        ['python', '-m', 'pytest', tf, '--tb=short', '-q'],
        capture_output=True, text=True, cwd='D:\\qrconsult_backup\\nautilus'
    )
    output = result.stdout + result.stderr
    match = re.search(r'(\d+)\s+passed', output)
    count = match.group(1) if match else '?'
    print(f"  {os.path.basename(tf)}: {count} passed")