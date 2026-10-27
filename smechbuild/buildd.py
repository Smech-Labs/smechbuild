"""All-in-one mode: queue, builder and publisher in one process on one host.
For several machines use `smechbuild serve` and `smechbuild builder`."""

import os
import socket
import traceback

from . import build as build_mod
from . import errors, graph, recipe, repo, signing, state


def refresh(cfg, st):
    """Reload recipes and repo, recompute the plan, update the queue. Returns recipes."""
    recipes = recipe.load_all(cfg.pkgs)
    verdicts = graph.plan(recipes, repo.load_buildinfos(cfg.repo), repo.load_repo_state(cfg.repo),
                          builder_digest=build_mod.builder_digest())
    edges, _ = graph.build_edges(recipes)
    weights = {n: len(graph.reverse_closure(edges, [n])) for n in recipes}
    st.sync(recipes, verdicts, {n: recipe.digest(r) for n, r in recipes.items()},
            arch=cfg.arch, weights=weights)
    return recipes


def builder_id():
    return socket.gethostname()


def archive_key(cfg):
    return cfg.archive_key or None


def build_one(cfg, st, only=None, log=print):
    """Claim and build one source. Returns its name, or None when nothing is ready."""
    st.reap(cfg.max_transient_attempts)
    recipes = refresh(cfg, st)
    job = st.claim(builder_id(), [cfg.arch], cfg.lease_seconds, only=only)
    if job is None:
        return None
    r = recipes[job["name"]]
    view = repo.LocalView(cfg.repo)
    try:
        outputs, buildinfo, log_path = build_mod.build(cfg, r, view, binnmu=job["binnmu"], log=log)
        repo.publish(cfg.repo, outputs, buildinfo, sign_key=archive_key(cfg))
    except errors.SmechbuildError as e:
        kind = errors.classify(e)
        st.finish_attempt(job["attempt"], builder_id(), kind, str(e)[:2000],
                          max_transient=cfg.max_transient_attempts)
        log(f"[{job['name']}] FAILED ({kind}): {e}")
    except Exception:  # a bug in smechbuild itself: record it, keep the daemon alive
        tb = traceback.format_exc()
        st.finish_attempt(job["attempt"], builder_id(), "permanent", "internal error:\n" + tb[-1800:])
        log(f"[{job['name']}] INTERNAL ERROR:\n{tb}")
    else:
        st.finish_attempt(job["attempt"], builder_id(), "ok", f"built {buildinfo['version']}",
                          binary_version=buildinfo["version"], log_path=log_path)
        log(f"[{job['name']}] built {buildinfo['version']}: {', '.join(o['name'] for o in buildinfo['outputs'])}")
    refresh(cfg, st)  # dependents may now be ready, or need a rebuild
    return job["name"]


def run(cfg, st, max_builds=None, log=print):
    done = 0
    while max_builds is None or done < max_builds:
        name = build_one(cfg, st, log=log)
        if name is None:
            break
        if st.get(name, cfg.arch)["state"] == "built":
            done += 1
    return done
