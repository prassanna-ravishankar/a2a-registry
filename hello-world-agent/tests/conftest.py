import os

# main builds its card at import; point it at the in-process test host.
os.environ.setdefault("AGENT_URL", "http://hello.test")
