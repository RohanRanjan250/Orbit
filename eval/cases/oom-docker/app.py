import os
print("building in-memory search index", flush=True)
index = []
while True:
    index.append(bytearray(8 * 1024 * 1024))
