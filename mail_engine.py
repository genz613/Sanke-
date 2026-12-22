"""Forward imports to the original engine, including in fresh child processes."""
import sys
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
from engine_location import ENGINE

spec = PathFinder.find_spec(__name__, [str(ENGINE.parent)])
if not spec or not spec.submodule_search_locations:
    raise ImportError("Original mail engine package unavailable")
package = module_from_spec(spec)
sys.modules[__name__] = package
spec.loader.exec_module(package)
