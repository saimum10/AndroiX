PREFIX := /usr

USE_SYSTEMD ?= 1
USE_DBUS_ACTIVATION ?= 1
USE_NFTABLES ?= 0

SYSCONFDIR := /etc

# App icon: the picture named icon.png in the repository root (any PNG; it need not be square).
# Override with e.g.  make install ICON_SRC=/path/to/other.png
ICON_SRC ?= icon.png
ICON_NAME := androix
WAYDROID_DIR := $(PREFIX)/lib/androix
BIN_DIR := $(PREFIX)/bin
APPS_DIR := $(PREFIX)/share/applications
APPS_DIRECTORY_DIR := $(PREFIX)/share/desktop-directories
APPS_MENU_DIR := $(SYSCONFDIR)/xdg/menus/applications-merged
METAINFO_DIR := $(PREFIX)/share/metainfo
ICONS_DIR := $(PREFIX)/share/icons
SYSD_DIR := $(PREFIX)/lib/systemd/system
SYSD_USER_DIR := $(PREFIX)/lib/systemd/user
DBUS_DIR := $(PREFIX)/share/dbus-1
POLKIT_DIR := $(PREFIX)/share/polkit-1
APPARMOR_DIR := $(SYSCONFDIR)/apparmor.d

INSTALL_WAYDROID_DIR := $(DESTDIR)$(WAYDROID_DIR)
INSTALL_BIN_DIR := $(DESTDIR)$(BIN_DIR)
INSTALL_APPS_DIR := $(DESTDIR)$(APPS_DIR)
INSTALL_APPS_DIRECTORY_DIR := $(DESTDIR)$(APPS_DIRECTORY_DIR)
INSTALL_APPS_MENU_DIR := $(DESTDIR)$(APPS_MENU_DIR)
INSTALL_METAINFO_DIR := $(DESTDIR)$(METAINFO_DIR)
INSTALL_ICONS_DIR := $(DESTDIR)$(ICONS_DIR)
INSTALL_SYSD_DIR := $(DESTDIR)$(SYSD_DIR)
INSTALL_SYSD_USER_DIR := $(DESTDIR)$(SYSD_USER_DIR)
INSTALL_DBUS_DIR := $(DESTDIR)$(DBUS_DIR)
INSTALL_POLKIT_DIR := $(DESTDIR)$(POLKIT_DIR)
INSTALL_APPARMOR_DIR := $(DESTDIR)$(APPARMOR_DIR)

build:
	@echo "Nothing to build, run 'make install' to copy the files!"

install: install_icons
	install -d $(INSTALL_WAYDROID_DIR) $(INSTALL_BIN_DIR) $(INSTALL_DBUS_DIR)/system.d $(INSTALL_POLKIT_DIR)/actions
	install -d $(INSTALL_APPS_DIR)
	install -d $(INSTALL_APPS_DIRECTORY_DIR) $(INSTALL_APPS_MENU_DIR)
	cp -a data tools waydroid.py $(INSTALL_WAYDROID_DIR)
	find $(INSTALL_WAYDROID_DIR) -name __pycache__ -type d -prune -exec rm -rf {} +
	# executable bits get lost when the sources are uploaded through a web page or a zip
	chmod 755 $(INSTALL_WAYDROID_DIR)/waydroid.py $(INSTALL_WAYDROID_DIR)/data/scripts/*.sh
	ln -sf \
		$$(realpath --relative-to=$(INSTALL_BIN_DIR) $(INSTALL_WAYDROID_DIR)/waydroid.py) \
		$(INSTALL_BIN_DIR)/androix
	rm -f $(INSTALL_WAYDROID_DIR)/data/androix.svg
	rm -f $(INSTALL_WAYDROID_DIR)/data/AppIcon.png
	mv $(INSTALL_WAYDROID_DIR)/data/*.desktop $(INSTALL_APPS_DIR)
	mv $(INSTALL_WAYDROID_DIR)/data/*.menu $(INSTALL_APPS_MENU_DIR)
	mv $(INSTALL_WAYDROID_DIR)/data/*.directory $(INSTALL_APPS_DIRECTORY_DIR)
	# .apks / .xapk / .apkm file types
	install -d $(DESTDIR)$(PREFIX)/share/mime/packages
	mv $(INSTALL_WAYDROID_DIR)/data/androix-mime.xml $(DESTDIR)$(PREFIX)/share/mime/packages/
	@if [ -z "$(DESTDIR)" ] && command -v update-mime-database >/dev/null 2>&1; then \
		update-mime-database $(PREFIX)/share/mime || true; \
	fi
	# AppStream metainfo still carries Waydroid branding; not shipped until AndroiX has its own (Phase 11).
	rm -f $(INSTALL_WAYDROID_DIR)/data/*.metainfo.xml
	cp dbus/id.waydro.Container.conf $(INSTALL_DBUS_DIR)/system.d/
	cp dbus/id.waydro.Container.policy $(INSTALL_POLKIT_DIR)/actions/
	if [ $(USE_DBUS_ACTIVATION) = 1 ]; then \
		install -d $(INSTALL_DBUS_DIR)/system-services; \
		cp dbus/id.waydro.Container.service $(INSTALL_DBUS_DIR)/system-services/; \
	fi
	if [ $(USE_SYSTEMD) = 1 ]; then \
		install -d $(INSTALL_SYSD_DIR); \
		cp systemd/androix-container.service $(INSTALL_SYSD_DIR); \
		install -d $(INSTALL_SYSD_USER_DIR); \
		cp systemd/androix-session.service systemd/androix-desktop.service systemd/androix-bridge.service $(INSTALL_SYSD_USER_DIR); \
	fi
	@if [ -z "$(DESTDIR)" ] && command -v update-desktop-database >/dev/null 2>&1; then \
		update-desktop-database -q $(APPS_DIR) || true; \
	fi
	@if [ -x build/bridge/androix-bridge ]; then $(MAKE) --no-print-directory install_bridge; \
	else echo "note: build/bridge/androix-bridge not built: 'androix start' without --headless needs it (make bridge, then make install)"; fi
	if [ $(USE_NFTABLES) = 1 ]; then \
		sed '/LXC_USE_NFT=/ s/false/true/' -i $(INSTALL_WAYDROID_DIR)/data/scripts/waydroid-net.sh; \
	fi

# Installs the application icon (theme name "androix"): icon.png from the repo root, scaled to the
# hicolor sizes; if icon.png is missing, the bundled data/androix.svg is used instead.
install_icons:
	install -d $(INSTALL_ICONS_DIR)/hicolor
	@if [ -f "$(ICON_SRC)" ]; then \
		echo "App icon: $(ICON_SRC)"; \
		python3 scripts/install-icons.py --src "$(ICON_SRC)" --dest "$(INSTALL_ICONS_DIR)" --name $(ICON_NAME) || exit 1; \
		rm -f $(INSTALL_ICONS_DIR)/hicolor/scalable/apps/$(ICON_NAME).svg; \
	else \
		echo "note: $(ICON_SRC) not found, using the bundled data/androix.svg as app icon"; \
		rm -f $(INSTALL_ICONS_DIR)/hicolor/*x*/apps/$(ICON_NAME).png; \
		install -D -m 644 data/androix.svg $(INSTALL_ICONS_DIR)/hicolor/scalable/apps/$(ICON_NAME).svg; \
	fi
	@if [ -z "$(DESTDIR)" ] && command -v gtk-update-icon-cache >/dev/null 2>&1; then \
		gtk-update-icon-cache -q -f -t $(ICONS_DIR)/hicolor || true; \
	fi

install_apparmor:
	install -d $(INSTALL_APPARMOR_DIR) $(INSTALL_APPARMOR_DIR)/lxc
	mkdir -p $(INSTALL_APPARMOR_DIR)/local/
	touch $(INSTALL_APPARMOR_DIR)/local/adbd
	touch $(INSTALL_APPARMOR_DIR)/local/android_app
	touch $(INSTALL_APPARMOR_DIR)/local/lxc-waydroid
	cp -f data/configs/apparmor_profiles/adbd $(INSTALL_APPARMOR_DIR)/adbd
	cp -f data/configs/apparmor_profiles/android_app $(INSTALL_APPARMOR_DIR)/android_app
	cp -f data/configs/apparmor_profiles/lxc-waydroid $(INSTALL_APPARMOR_DIR)/lxc/lxc-waydroid
	# Load the profiles if not just packaging
	if [ -z $(DESTDIR) ] && { aa-enabled --quiet || systemctl is-active -q apparmor; } 2>/dev/null; then \
		apparmor_parser -r -T -W "$(INSTALL_APPARMOR_DIR)/adbd"; \
		apparmor_parser -r -T -W "$(INSTALL_APPARMOR_DIR)/android_app"; \
		apparmor_parser -r -T -W "$(INSTALL_APPARMOR_DIR)/lxc/lxc-waydroid"; \
	fi

.PHONY: bridge install_bridge test install_icons

# BRIDGE_MESON_ARGS: extra meson options, e.g. -Dwerror=true (CI) or -Dbuildtype=debug.
BRIDGE_MESON_ARGS ?=
# AndroiX X11 display backend (Phase 4): androix-bridge + androix-test-client. Needs meson, ninja and the
# libraries of `scripts/install-deps-debian13.sh --bridge-dev`. Installs to $(PREFIX)/lib/androix/bin.
bridge:
	meson setup --reconfigure build/bridge bridge --prefix=$(PREFIX) $(BRIDGE_MESON_ARGS) || meson setup build/bridge bridge --prefix=$(PREFIX) $(BRIDGE_MESON_ARGS)
	meson compile -C build/bridge

install_bridge:
	meson install -C build/bridge --no-rebuild $(if $(DESTDIR),--destdir "$(abspath $(DESTDIR))")

test:
	python3 -m unittest discover -s tests -v
