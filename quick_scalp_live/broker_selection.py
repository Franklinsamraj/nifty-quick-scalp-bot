"""Per-card execution selection. Dhan remains the default; Zerodha is opt-in."""
import os

from dotenv import dotenv_values

from .broker import BrokerError


class BrokerSelection:
    def __init__(self, dhan, store, settings, workers):
        self.dhan, self.store, self.settings, self.workers = dhan, store, settings, workers
        self.zerodha = None
        self._zerodha_credentials = None
        self.enabled = os.getenv("ENABLE_ZERODHA_STRATEGY_EXECUTION", "").lower() in {"1", "true", "yes"}
        for worker in workers:
            saved = store.load_runtime_settings("execution_broker", strategy_id=worker.strategy_id) or {}
            owner = getattr(worker.position, "execution_broker", None) if worker.position and worker.mode == "live" else None
            name = owner or saved.get("broker", "dhan")
            if name not in {"dhan", "zerodha"}:
                raise BrokerError("Unknown persisted execution broker")
            if name == "zerodha":
                # Never restore a Zerodha position against Dhan, even if rollout is disabled.
                if not self.enabled:
                    raise BrokerError("Saved Zerodha routing requires ENABLE_ZERODHA_STRATEGY_EXECUTION")
                self._bind(worker, name, self._zerodha())
            else:
                worker.execution_broker = "dhan"

    def _zerodha(self):
        config = dotenv_values(self.settings.project_root / ".env")
        if not all(config.get(key) for key in ("KITE_API_KEY", "KITE_ACCESS_TOKEN", "KITE_CLIENT_ID")):
            raise BrokerError("Configure and verify Kite login first")
        credentials = (config["KITE_API_KEY"], config["KITE_ACCESS_TOKEN"],
                       config["KITE_CLIENT_ID"])
        if self.zerodha is None or credentials != self._zerodha_credentials:
            from .order_audit import AuditedOrderClient
            from .zerodha_broker import KiteExecutionClient, ZerodhaLiveBroker
            if self.zerodha is not None:
                self.zerodha.stop_entry_snapshot_refresh()
            client = KiteExecutionClient(config["KITE_API_KEY"], config["KITE_ACCESS_TOKEN"], config["KITE_CLIENT_ID"], self.store)
            self.zerodha = ZerodhaLiveBroker(client,
                option_stop_limit_buffer_ticks=getattr(self.settings, "option_stop_limit_buffer_ticks", 2))
            self.zerodha.rest = AuditedOrderClient(client, self.store)
            self.zerodha.tracked_positions = lambda: [w.position for w in self.workers
                if w.mode == "live" and w.position is not None and getattr(w.position, "execution_broker", "dhan") == "zerodha"]
            self.zerodha.start_entry_snapshot_refresh(client)
            self._zerodha_credentials = credentials
        return self.zerodha

    @staticmethod
    def _bind(worker, name, broker):
        worker.execution_broker = name
        worker._live_broker = broker
        if worker.mode == "live":
            worker.broker = broker

    def select(self, strategy_id, name):
        worker = next((w for w in self.workers if w.strategy_id == strategy_id), None)
        if worker is None:
            raise ValueError("Unknown strategy")
        if name not in {"dhan", "zerodha"}:
            raise ValueError("Broker must be dhan or zerodha")
        if worker.position is not None:
            raise ValueError("Close the current position before changing broker")
        if not worker.manual_paused:
            raise ValueError("Pause the strategy before changing broker")
        if self.store.has_unsettled_broker_intents(strategy_id):
            raise ValueError("Resolve pending or uncertain broker orders before changing broker")
        if name == "zerodha" and not self.enabled:
            raise ValueError("Zerodha strategy execution is not enabled on this server")
        broker = self.dhan if name == "dhan" else self._zerodha()
        if name == "zerodha":
            broker.preflight()
        self.store.save_runtime_settings("execution_broker", {"broker": name}, strategy_id=strategy_id)
        self._bind(worker, name, broker)
        self.store.event("INFO", "EXECUTION_BROKER_SELECTED", strategy_id=strategy_id, broker=name)
        return {"ok": True, "broker": name}

    def stop(self):
        if self.zerodha is not None:
            self.zerodha.stop_entry_snapshot_refresh()
