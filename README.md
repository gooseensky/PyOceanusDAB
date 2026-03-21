# PyOctopusDAB

## Connecting an Existing Local Project

If you already have a project locally, you can connect it to this repository without overwriting your local files:

```bash
git remote add origin https://github.com/gooseensky/PyOctopusDAB.git
git fetch origin
git branch --set-upstream-to=origin/main <your-branch>
```

> **Note:** Replace `<your-branch>` with your local branch name. Run `git branch` to see your current branch name.

Then merge only what you need from the remote (e.g. the `.gitignore` and `LICENSE`):

```bash
git merge origin/main --allow-unrelated-histories
```

> **Note:** If both your local project and this repository contain files with the same name (e.g. `.gitignore`), Git may report merge conflicts. Review each conflict carefully, resolve them manually, and then commit the result before pushing.

This will bring in the `.gitignore` and `LICENSE` from this repo while keeping all your existing local files intact.