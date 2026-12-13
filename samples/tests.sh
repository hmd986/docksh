# Sample favorite set: tests
# Load with: /fav load tests samples/tests.sh

# Run docksh PTY integration tests
python3 tests/test_docksh.py

# Run Python unit tests quietly
pytest -q # fast test run

# Run Node/npm test suite
npm test # frontend or JS tests

# Check git working tree before running tests
git status -sb
