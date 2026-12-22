PREFIX ?= $(HOME)/.local
BINDIR := $(PREFIX)/bin
HOOKDIR := $(PREFIX)/share/sonar

.PHONY: install uninstall check

install: check
	mkdir -p $(BINDIR) $(HOOKDIR)
	cp src/sonar_lib.py src/sonar-state.py $(HOOKDIR)/
	cp src/sonar $(BINDIR)/sonar
	@if [ "$(PREFIX)" != "$(HOME)/.local" ]; then \
		sed -i 's|~/\.local/share/sonar|$(HOOKDIR)|' $(BINDIR)/sonar; \
		grep -q '$(HOOKDIR)' $(BINDIR)/sonar || { echo "PREFIX substitution failed"; exit 1; }; \
		echo "share path substituted for PREFIX=$(PREFIX)"; \
	fi
	mkdir -p $(HOOKDIR)/adapters/devin $(HOOKDIR)/adapters/claude-code
	cp adapters/devin/sonar-state.sh $(HOOKDIR)/adapters/devin/
	cp adapters/claude-code/sonar-state.sh $(HOOKDIR)/adapters/claude-code/
	chmod +x $(BINDIR)/sonar $(HOOKDIR)/sonar-state.py $(HOOKDIR)/adapters/devin/sonar-state.sh $(HOOKDIR)/adapters/claude-code/sonar-state.sh
	@echo "installed: $(BINDIR)/sonar + $(HOOKDIR)/"
	@echo "next: sonar baseline snapshot --write"

uninstall:
	rm -f $(BINDIR)/sonar
	rm -rf $(HOOKDIR)
	@echo "removed binary + hooks. State left in place:"
	@echo "  ~/.local/state/sonar  (delete for full removal)"
	@echo "  ~/.config/sonar       (your baseline — delete only if sure)"

check:
	@command -v systemctl >/dev/null || { echo "needs systemd"; exit 1; }
	@python3 -c "import tomllib" 2>/dev/null || { echo "needs python3.11+"; exit 1; }
	@python3 -m py_compile src/sonar_lib.py src/sonar-state.py src/sonar && echo "compile ok"
