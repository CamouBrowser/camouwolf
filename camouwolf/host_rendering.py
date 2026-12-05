import importlib
import sys

sys.modules[__name__] = importlib.import_module("camoucore.camouwolf.host_rendering")
