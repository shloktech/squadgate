"""Docker asks this every few seconds: does the server answer, and can it open its catalog?"""

from urllib.request import urlopen

urlopen(
    "http://127.0.0.1:8000/api/health", timeout=4
)  # raises, and so ends with an error, for any answer but 200
