# Sample favorite set: reset
# Load with: /fav load reset samples/reset.sh

# Discard unstaged changes in tracked files
git checkout -- . # careful: reverts local edits

# Remove untracked files and directories (dry-run first)
git clean -fdn # preview what would be removed

# Reset terminal display and clear scrollback
clear

# Return to workspace root
cd ~
