import fs from "node:fs";
import path from "node:path";

export interface IssuedLicenseRecord {
  code_hash: string;
  license_id: string;
  email: string;
  plan: "pro_lifetime";
  token: string;
  event_id: string;
  order_id: string;
  issued_at: number;
  exchanges: number;
  emailed: boolean;
}

interface PersistedState {
  processed_events: Record<string, { order_id: string; license_id: string; processed_at: number }>;
  licenses_by_code_hash: Record<string, IssuedLicenseRecord>;
  license_id_by_order: Record<string, string>;
}

function emptyState(): PersistedState {
  return {
    processed_events: {},
    licenses_by_code_hash: {},
    license_id_by_order: {},
  };
}

export class StoreDatabase {
  private readonly filePath: string;
  private state: PersistedState;

  constructor(filePath: string) {
    this.filePath = path.resolve(filePath);
    this.state = this.load();
  }

  private load(): PersistedState {
    if (!fs.existsSync(this.filePath)) {
      return emptyState();
    }
    const raw = fs.readFileSync(this.filePath, "utf8");
    const parsed = JSON.parse(raw) as Partial<PersistedState>;
    return {
      processed_events: parsed.processed_events ?? {},
      licenses_by_code_hash: parsed.licenses_by_code_hash ?? {},
      license_id_by_order: parsed.license_id_by_order ?? {},
    };
  }

  private persist(): void {
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    const tmpPath = `${this.filePath}.tmp-${process.pid}-${Date.now()}`;
    fs.writeFileSync(tmpPath, JSON.stringify(this.state, null, 2), { mode: 0o600 });
    fs.renameSync(tmpPath, this.filePath);
  }

  hasProcessed(eventId: string, orderId?: string): boolean {
    if (eventId && this.state.processed_events[eventId]) {
      return true;
    }
    if (orderId && this.state.license_id_by_order[orderId]) {
      return true;
    }
    return false;
  }

  recordIssuedLicense(record: IssuedLicenseRecord): void {
    this.state.licenses_by_code_hash[record.code_hash] = record;
    this.state.processed_events[record.event_id] = {
      order_id: record.order_id,
      license_id: record.license_id,
      processed_at: record.issued_at,
    };
    if (record.order_id) {
      this.state.license_id_by_order[record.order_id] = record.license_id;
    }
    this.persist();
  }

  markEmailed(codeHash: string): void {
    const rec = this.state.licenses_by_code_hash[codeHash];
    if (rec) {
      rec.emailed = true;
      this.persist();
    }
  }

  exchangeByCodeHash(codeHash: string): IssuedLicenseRecord | null {
    const rec = this.state.licenses_by_code_hash[codeHash];
    if (!rec) {
      return null;
    }
    rec.exchanges += 1;
    this.persist();
    return rec;
  }

  stats(): { orders: number; licenses: number } {
    return {
      orders: Object.keys(this.state.license_id_by_order).length,
      licenses: Object.keys(this.state.licenses_by_code_hash).length,
    };
  }
}
