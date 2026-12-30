import sys

if sys.argv[1:2] in (["setup"], ["uninstall"]):
    # These run before the packages of the helper are installed.
    from .setup import main as start
    sys.exit(start(sys.argv[1:]))

from .main import main

sys.exit(main())
