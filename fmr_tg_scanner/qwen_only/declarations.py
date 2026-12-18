import re

def suffix_only(value):
    return bool(re.fullmatch(r'(?i)(?:(?:pro|max|plus|lite|ultra|nfc|5g|4g|se|prime|mini|global|india|edition)\s*)+',value.strip()))
