"""The browser release this `camouwolf` package was released with.

Data only: `browser-pin.json` beside this file names the one browser release
built from the same sources as this package (see browser_pin in the launcher,
https://github.com/CamouBrowser/camoucore). A development checkout carries
`{}`, which pins nothing. Read it as

    importlib.resources.files("camouwolf_pin") / "browser-pin.json"
"""
