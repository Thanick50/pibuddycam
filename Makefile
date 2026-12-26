.PHONY: help install reconfigure uninstall check-config test

CONFIG ?= ~/printer_data/config/pibuddycam.conf
PYTHON ?= python3

help:
	@echo "PiBuddyCam Klipper Plugin (Crowsnest-style)"
	@echo ""
	@echo "Targets:"
	@echo "  sudo make install       Run interactive installer (deps, venv, config, Moonraker, systemd)"
	@echo "  sudo make reconfigure   Re-run guided configuration wizard and restart service"
	@echo "  sudo make uninstall     Stop and remove pibuddycam.service and moonraker.asvc entry"
	@echo "  make check-config       Validate pibuddycam.conf (CONFIG=$(CONFIG))"
	@echo "  make test               Run unit tests"

install:
	@bash install.sh

reconfigure:
	@bash install.sh --reconfigure

uninstall:
	@bash uninstall.sh

check-config:
	@$(PYTHON) -m klipper.daemon -c $(CONFIG) --check-config

test:
	@$(PYTHON) -m unittest discover -s tests/klipper -t . -v
