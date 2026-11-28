"""`python -m gate ...` is the approval CLI (the same as `python -m gate.send_gate`)."""

from .send_gate import main

raise SystemExit(main())
