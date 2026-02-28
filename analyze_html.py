import re

html = open('data/grok_page.html').read()

# Find Video button context
print("=== VIDEO BUTTON CONTEXT ===")
for m in re.finditer(r'.{300}Video.{300}', html):
    print(m.group())
    print("\n---\n")

# Find contenteditable context
print("\n=== CONTENTEDITABLE CONTEXT ===")
for m in re.finditer(r'.{200}contenteditable.{200}', html):
    print(m.group())
    print("\n---\n")

# Find send/submit button
print("\n=== SEND/SUBMIT CONTEXT ===")
for m in re.finditer(r'.{200}(send|submit|arrow).{200}', html, re.IGNORECASE):
    text = m.group()
    if 'button' in text.lower() or 'aria' in text.lower():
        print(text)
        print("\n---\n")

# Find "Imagine" page-specific elements
print("\n=== IMAGINE PAGE ELEMENTS ===")
for m in re.finditer(r'.{200}Imagine.{200}', html):
    text = m.group()
    if any(x in text for x in ['button', 'href', 'nav', 'tab', 'link']):
        print(text)
        print("\n---\n")

# Find Model select button  
print("\n=== MODEL SELECT ===")
for m in re.finditer(r'.{300}Model select.{300}', html):
    print(m.group())
    print("\n---\n")

# Find drop-container context
print("\n=== DROP CONTAINER ===")
for m in re.finditer(r'.{300}drop-container.{300}', html):
    print(m.group())
    print("\n---\n")
