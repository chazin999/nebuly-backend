"""Tempo real: conexões SSE por usuário, presença (online/offline) e entrega de eventos. Estado em memória de UM processo:
as notificações são gravadas no banco, então nada se perde se o processo reiniciar; a presença é reconstruída pelas conexões."""
import queue
import threading


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.conns = {}  # sub -> set(queue.Queue)

    def is_online(self, sub) -> bool:
        with self.lock:
            return bool(self.conns.get(sub))

    def online_count(self) -> int:
        with self.lock:
            return sum(1 for v in self.conns.values() if v)

    def register(self, sub):
        """Devolve (fila, primeira_conexao)."""
        q = queue.Queue(maxsize=100)
        with self.lock:
            s = self.conns.setdefault(sub, set())
            first = not s
            s.add(q)
        return q, first

    def unregister(self, sub, q) -> bool:
        """Devolve True se era a última conexão (ficou offline)."""
        with self.lock:
            s = self.conns.get(sub)
            if not s:
                return False
            s.discard(q)
            if not s:
                del self.conns[sub]
                return True
            return False

    def publish(self, sub, event: dict) -> int:
        with self.lock:
            targets = list(self.conns.get(sub, ()))
        n = 0
        for q in targets:
            try:
                q.put_nowait(event); n += 1
            except queue.Full:
                pass  # cliente lento: o evento fica salvo como notificação no banco
        return n
