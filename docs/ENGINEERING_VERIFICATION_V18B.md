# Isolated engineering verification

Engineering verification and legacy improvement checks use Bubblewrap on Linux.
The sandbox has a private network namespace and exposes system tool directories
read-only, an isolated temporary directory and one candidate workspace. The
owner's home, live project tree and credential environment are outside the
sandbox. Legacy checks run against a fresh copy of eligible files and cannot
write back changes to the evaluated tree.

Core Python checks use system Python at `/usr/bin/python3`. Running the full
Core inside the sandbox requires Python 3.11 or newer. An optional
language adapter can run only if its toolchain and dependencies are available
from the allowed system directories or the candidate. An unavailable backend
or failed command blocks verification. The runner installs no dependencies.

The separate evaluator, authorization decision and transactional promotion
steps remain necessary. Production promotion requires current sandbox evidence
before changing the main tree and again during post-verification. Injected
runners exercise fixtures without claiming production isolation.

The Core CI workflow runs the offline unit suite and a Linux conformance check.
The conformance check verifies candidate writes, private scratch space, an
unshared network namespace, and exclusion of a synthetic external file and
parent environment marker. Run it on a Linux host with Bubblewrap enabled:

```bash
SIRA_REQUIRE_SANDBOX=1 python3 -m unittest discover -s tests -p test_candidate_sandbox.py -v
```
