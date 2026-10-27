"""Error base: every failure says whether retrying could help.

transient=True  -> infrastructure (network, container runtime, mirror): give the
                   job back with a delay.
transient=False -> the build or the input is wrong: it stays failed until the
                   recipe changes or someone retries it by hand.
"""


class SmechbuildError(Exception):
    def __init__(self, msg, transient=False):
        super().__init__(msg)
        self.transient = transient


def classify(exc) -> str:
    return "transient" if getattr(exc, "transient", False) else "permanent"
