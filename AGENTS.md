# LS Companion

## Release notes

- Track changes in `RELEASE_NOTES.md` under `## Unreleased` as you work. Before a release, review the changes since the previous published build. For a full release, include important changes that stable users have only seen in betas.
- Write one short paragraph per feature or significant fix, one to three lines each. Use plain language. Say what changed, where the user will see it and what they need to do, if anything.
- Skip minor layout changes, internal refactors, routine maintenance, test counts and build details. Avoid promotional language, filler and generic summaries.
- Keep past build sections intact. The Python scripts move pending notes under the exact GitHub tag and leave a blank `## Unreleased` section. The publisher reads only the matching section. Automated FriedSnowman updates add their own entry and preserve pending notes.

## Publishing

1. Publish only when requested. Check the branch, remote, version and all changes, including untracked files. The scripts stage every non-ignored change, including deletions.
2. From `main`, use `python create_full_release.py --dry-run` for a full release or `python create_beta_release.py --dry-run` for a beta. Check the proposed version and notes. Full releases normally increment the minor number and reset the patch to zero. For a specific full version requested by the user, pass `--version X.Y.0` for both the preview and push. Betas increment the patch.
3. Run the relevant Python and JavaScript tests. Use the same script without `--dry-run` and pass a short `--message` describing the release.
4. Check the GitHub Actions build and tests, then verify the published tag, notes, channel and installer assets. A heading records a build attempt. Confirm publication on GitHub before treating the notes as shipped.
5. If the push failed after committing, retry the existing commit. For a failed build, rerun the workflow when possible. If a fix needs a new build, carry any unpublished feature descriptions into `## Unreleased`. Never overwrite a published tag.
