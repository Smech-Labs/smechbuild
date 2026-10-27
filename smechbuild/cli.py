"""smechbuild command line."""

import argparse
import os
import sys
import time

from . import build as build_mod, buildd, bootstrap, builder, config, graph, recipe, registry, repo, server, service, signing, state


def _cfg(args):
    return config.load(args.config)


def cmd_check(args):
    cfg = _cfg(args)
    try:
        recipes = recipe.load_all(cfg.pkgs)
    except recipe.RecipeError as e:
        print(e, file=sys.stderr)
        return 1
    edges, external = graph.build_edges(recipes)
    try:
        order = graph.toposort(edges)
    except graph.CycleError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{len(recipes)} source package(s), build order: {' '.join(order)}")
    for n in order:
        if external[n]:
            print(f"  {n}: from the base system: {', '.join(external[n])}")
    return 0


def cmd_plan(args):
    cfg = _cfg(args)
    recipes = recipe.load_all(cfg.pkgs)
    verdicts = graph.plan(recipes, repo.load_buildinfos(cfg.repo), repo.load_repo_state(cfg.repo),
                          builder_digest=build_mod.builder_digest())
    for n in sorted(verdicts):
        v = verdicts[n]
        print(f"{n:24} {v.state:12} {'; '.join(v.reasons)}")
    return 0


def cmd_status(args):
    cfg = _cfg(args)
    st = state.State(cfg.db)
    buildd.refresh(cfg, st)
    for row in st.all():
        print(f"{row['name']:24} {row['version']:14} {row['state']:12} {row['reason'][:70]}")
    return 0


def cmd_bootstrap(args):
    cfg = _cfg(args)
    print("importing toolchain sysroot:")
    bootstrap.import_toolchain(cfg)
    return 0


def cmd_build(args):
    cfg = _cfg(args)
    st = state.State(cfg.db)
    buildd.refresh(cfg, st)
    row = st.get(args.source, cfg.arch)
    if row is None:
        print(f"no such source: {args.source}", file=sys.stderr)
        return 1
    if row["state"] != "needs-build":
        print(f"{args.source} is {row['state']}: {row['reason']}", file=sys.stderr)
        return 1
    buildd.build_one(cfg, st, only=args.source, log=print)
    row = st.get(args.source, cfg.arch)
    print(f"{args.source}: {row['state']}")
    return 0 if row["state"] == "built" else 1


def cmd_buildd(args):
    cfg = _cfg(args)
    st = state.State(cfg.db)
    while True:
        st.reap(cfg.max_transient_attempts)
        n = buildd.run(cfg, st, max_builds=args.max)
        if args.once or args.max is not None:
            print(f"built {n} source(s)")
            return 0
        time.sleep(args.interval)


def cmd_retry(args):
    cfg = _cfg(args)
    state.State(cfg.db).retry(args.source, cfg.arch)
    return 0


def cmd_history(args):
    cfg = _cfg(args)
    st = state.State(cfg.db)
    for h in st.history(args.source, cfg.arch):
        print(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(h["at"])),
              f"{h['old'] or '-':12} -> {h['new']:12} {h['note'][:80]}")
    return 0


def cmd_keygen(args):
    pub = signing.generate_key(args.path)
    print(f"private key: {args.path}  (keep it on the machine that uses it; mode 0600)")
    print(f"public key:  {pub}")
    print(f"fingerprint: {signing.fingerprint(signing.read_text(pub))}")
    return 0


def cmd_serve(args):
    cfg = _cfg(args)
    if not cfg.archive_key and not args.insecure:
        print("smechbuild: no archive_key configured, so the repository would be served unsigned. "
              "Set archive_key, or pass --insecure for local development.", file=sys.stderr)
        return 1
    server.serve(service.Service(cfg), tls_cert=cfg.tls_cert or None, tls_key=cfg.tls_key or None)
    return 0


def cmd_builder(args):
    cfg = _cfg(args)
    if not cfg.archive_pubkey and not cfg.allow_unsigned:
        print("smechbuild: archive_pubkey is not set; refusing to build from an unsigned repository "
              "(set allow_unsigned = true for local development).", file=sys.stderr)
        return 1
    return builder.run(cfg, once=args.once, poll=args.poll)


def cmd_reindex(args):
    cfg = _cfg(args)
    with repo.lock(cfg.repo):
        repo.write_indexes(cfg.repo, cfg.archive_key or None)
    print("indexes rewritten" + (" and signed" if cfg.archive_key else " (unsigned)"))
    return 0


def cmd_builders(args):
    cfg = _cfg(args)
    for b in registry.Registry(cfg.builders).all():
        print(f"{b.name:20} {'enabled ' if b.enabled else 'DISABLED'} arches={','.join(b.arches)} "
              f"key={signing.fingerprint(b.pubkey)[:16]}")
    return 0


def cmd_verify_status(args):
    cfg = _cfg(args)
    st = state.State(cfg.db)
    rows = st.verifications(args.source)
    for v in rows:
        print(f"{v['name']:20} {v['binary_version']:16} {v['state']:9} built-by={v['original_builder']:12} "
              f"checked-by={v['verifier'] or '-':12} {v['detail'][:70]}")
    bad = [v for v in rows if v["state"] == "mismatch"]
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="smechbuild")
    ap.add_argument("-c", "--config", default="smechbuild.toml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, helptext in [
        ("check", cmd_check, "validate every recipe and the build-dependency graph"),
        ("plan", cmd_plan, "show what needs building, without touching the queue"),
        ("status", cmd_status, "refresh the queue and show every source's state"),
        ("bootstrap", cmd_bootstrap, "import the cross toolchain's sysroot as the first packages"),
    ]:
        sub.add_parser(name, help=helptext).set_defaults(fn=fn)
    p = sub.add_parser("build", help="build one source that needs building")
    p.add_argument("source")
    p.set_defaults(fn=cmd_build)
    p = sub.add_parser("buildd", help="build everything that is ready")
    p.add_argument("--once", action="store_true", help="stop when nothing is ready")
    p.add_argument("--max", type=int, help="stop after N builds")
    p.add_argument("--interval", type=int, default=60)
    p.set_defaults(fn=cmd_buildd)
    p = sub.add_parser("keygen", help="create an Ed25519 key pair")
    p.add_argument("path")
    p.set_defaults(fn=cmd_keygen)
    p = sub.add_parser("serve", help="run the central service (queue, upload ingest, repository)")
    p.add_argument("--insecure", action="store_true", help="allow running without an archive signing key")
    p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("builder", help="run a builder that takes work from a service")
    p.add_argument("--once", action="store_true")
    p.add_argument("--poll", type=int, default=30)
    p.set_defaults(fn=cmd_builder)
    sub.add_parser("reindex", help="rewrite and re-sign the repository indexes").set_defaults(fn=cmd_reindex)
    sub.add_parser("builders", help="list registered builders").set_defaults(fn=cmd_builders)
    p = sub.add_parser("verify-status", help="reproducibility checks (exit 1 if any build did not reproduce)")
    p.add_argument("source", nargs="?")
    p.set_defaults(fn=cmd_verify_status)
    for name, fn in (("retry", cmd_retry), ("history", cmd_history)):
        p = sub.add_parser(name)
        p.add_argument("source")
        p.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except (recipe.RecipeError, ValueError, FileNotFoundError) as e:
        print(f"smechbuild: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
