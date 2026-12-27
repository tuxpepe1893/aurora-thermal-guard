PREFIX ?= /usr
DESTDIR ?=
VERSION := 0.2.1
PKGNAME := aurora-thermal-guard

LIBEXECDIR := $(PREFIX)/libexec/aurora
BINDIR := $(PREFIX)/bin
ETCDIR := /etc/aurora
UNITDIR := $(PREFIX)/lib/systemd/system
PRESETDIR := $(PREFIX)/lib/systemd/system-preset

.PHONY: all install uninstall test dist

all:
	@echo "aurora-thermal-guard $(VERSION) (pure Python stdlib, no build step needed)"

install:
	install -D -p -m 0755 aurora-thermal-guard $(DESTDIR)$(LIBEXECDIR)/aurora-thermal-guard
	install -d $(DESTDIR)$(BINDIR)
	ln -sf ../libexec/aurora/aurora-thermal-guard $(DESTDIR)$(BINDIR)/aurora-thermal-guard
	install -D -p -m 0644 thermal-guard.conf $(DESTDIR)$(ETCDIR)/thermal-guard.conf
	install -D -p -m 0644 aurora-thermal-guard.service $(DESTDIR)$(UNITDIR)/aurora-thermal-guard.service
	install -D -p -m 0644 90-aurora-thermal-guard.preset $(DESTDIR)$(PRESETDIR)/90-aurora-thermal-guard.preset

uninstall:
	rm -f $(DESTDIR)$(BINDIR)/aurora-thermal-guard
	rm -f $(DESTDIR)$(LIBEXECDIR)/aurora-thermal-guard
	rm -f $(DESTDIR)$(UNITDIR)/aurora-thermal-guard.service
	rm -f $(DESTDIR)$(PRESETDIR)/90-aurora-thermal-guard.preset
	@echo "Note: $(DESTDIR)$(ETCDIR)/thermal-guard.conf left in place (remove manually if desired)."

test:
	pytest -v

dist:
	tmp=$$(mktemp --suffix=.tar.gz); \
	trap 'rm -f "$$tmp"' EXIT; \
	tar --transform 's,^\.,$(PKGNAME)-$(VERSION),' \
		--exclude='./.git' \
		--exclude='./__pycache__' \
		--exclude='./tests/__pycache__' \
		--exclude='./.pytest_cache' \
		--exclude='./$(PKGNAME)-$(VERSION).tar.gz' \
		-czf "$$tmp" . && \
	mv -f "$$tmp" $(PKGNAME)-$(VERSION).tar.gz && \
	trap - EXIT
