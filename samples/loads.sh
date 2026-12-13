# Sample favorite set: loads (repo & environment setup/loading)
# Load with: /fav load loads samples/loads.sh

# Fetch and prune all git remotes
git fetch --all --prune

# Pull latest changes with rebase
git pull --rebase # keep linear history

# Install or sync Node dependencies
npm ci # clean install from lockfile

# Show current branch and recent commits
git log --oneline -n 10
