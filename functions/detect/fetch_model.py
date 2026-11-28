"""Download the ONNX model at image-build time and verify its checksum.

Usage: python fetch_model.py <url> <dest> [sha256]
"""
import hashlib
import sys
import urllib.request

url, dest = sys.argv[1], sys.argv[2]
expected = sys.argv[3] if len(sys.argv) > 3 else ""
urllib.request.urlretrieve(url, dest)
with open(dest, "rb") as fh:
    digest = hashlib.sha256(fh.read()).hexdigest()
if expected and digest != expected:
    sys.exit(f"checksum mismatch for {url}: got {digest}, expected {expected}")
print(f"model saved to {dest} sha256={digest}")
