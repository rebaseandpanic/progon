# image-build

The e2e project of the kinds with `image_build`: each check of `checks/` passes only in the image built for its kind
from the folders of `e2e/.progon/images/`, which e2e_check commits beside the kind's profile in the row's own tree,
with a new file in the profile's `nonce` folder each set so the image's key is one no VM has. Seven profiles use it
(`e2e/.progon/image-build*.toml`, their rows in `e2e/expect/image-build*.toml`):

- `image-build`: the chain `base` -> `app` (`checks/image.sh`), the same key again, a kind in the `image` of
  `[defaults]` (`checks/plain.sh`);
- `image-build-run`: the run of an image (`checks/run.sh`, with `vol/repo.txt` under a VOLUME and `tools/e2e-env-tool`
  in a directory a prepare step names through `$PROGON_ENV`), the broker in glibc and musl images, BuildKit, a fixture,
  `network = "none"`;
- `image-build-mode`: a file of mode 0600 and `Dockerfile.dockerignore` taking precedence over `.dockerignore` (`checks/mode.sh`);
- `image-build-chain`: a chain of two folders edited between runs on one VM (`checks/chain.sh`);
- `image-build-fail`: a build that fails (`checks/unreached.sh` never runs);
- `image-build-roots`: one folder with a long step, the row of two roots of one VM (`checks/roots.sh`);
- `image-build-tools`: a minimal image (`checks/minimal.sh`) and images without what progon's runner needs; `calc/`,
  `test_calc.py` and `cosmic-ray.toml` are what `--since` (Cosmic Ray) and `--baseline-without sign-fix.patch` select.
