# ARCHIVED

# This project is archived and I'm not maintaining it anymore

SmechBuild is outdated, and I'd rather say that plainly than leave it sitting here looking alive. Please don't use it for anything new.

What that means in practice:

- No more updates, no security fixes and no support. If something in here breaks or turns out to be unsafe, nobody is going to fix it.
- The design and the recipes are old. I wouldn't trust them to build or package anything you care about.
- I don't read issues or pull requests here anymore, so please don't spend your time on them.

If you're running something that depends on it, I'm sorry for the hassle. Treat the code as a snapshot of how things used to work, and plan to move off it.

I'm leaving the repository online so the history isn't just wiped. You're welcome to read it and learn from it, and to fork it under its license. A fork is entirely your own responsibility, though, and I can't help you keep one running.

## What comes next

Build tooling for SmechOS is moving to the SSINCL tooling.

SSINCL stands for "SSINCL Is Not Clear Linux". It's a Clear Linux-style base system: the kind of distribution that keeps performance in mind, rebuilds a lot of things automatically, and has a short staging period before changes reach users. It's built from forks of the Clear Linux tooling and The Ur Project's Rust tooling (full credit to their authors, I'm building on what they already proved), and it uses the .spkg package format and spk, the same ones SmechOS uses. Everything in it is meant to be cross-compiled from a clean build environment, with nothing copied from the host machine.

SSINCL is still in development and nothing is released yet, so there's nothing to switch to today. When it's ready, it'll be announced in the other repositories of this organization.

Thanks to everyone who looked at this, tried it, or sent a fix.

Archived 2026-12-13.
