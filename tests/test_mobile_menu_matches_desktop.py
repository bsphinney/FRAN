"""The phone menu is a second, hand-written list. Engines was added to the desktop tabs only, so
the page could not be reached from a phone (2026-12-29). Every public desktop tab must be in both."""
import os
import re

HTML = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app", "templates",
                         "index.html")).read()


def test_every_public_desktop_tab_is_in_the_phone_menu():
    nav = HTML[HTML.index('id="navtabs"'):]
    nav = nav[:nav.index("</nav>")]
    desktop = [m.group(1) for m in re.finditer(r'<button data-view="([a-z]+)"([^>]*)>', nav)
               if "hidden" not in m.group(2)]
    assert "engines" in desktop and len(desktop) >= 8
    phone = set(re.findall(r"go\('([a-z]+)'\);closeMobileMenu\(\)", HTML))
    assert not [v for v in desktop if v not in phone]
