import { ApiClientError, apiClient } from "@/lib/apiClient";
import {
  buildAuditLogQueryParams,
  buildBillHistoryQueryParams,
  buildMenuQueryParams,
  buildRevenueReportQueryParams,
  generateIdempotencyKey,
  type BackendServiceName,
} from "@/lib/apiSmoke";
import { ENV } from "@/lib/env";
import type {
  ActiveBillsResponse,
  AuditLogListResponse,
  AuditLogQueryParams,
  BillHistoryQueryParams,
  BillHistoryResponse,
  CancelOrderRequest,
  CloseBillRequest,
  ClosedBillResponse,
  CreateMenuItemRequest,
  CreateQrOrderRequest,
  CreateStaffUserRequest,
  CreateTableRequest,
  CreateWaiterOrderRequest,
  DeactivateStaffUserResponse,
  KdsQueueResponse,
  MenuItemDto,
  MenuListResponse,
  MenuQueryParams,
  OrderResponse,
  OrderStatusTransitionResponse,
  QrMenuResponse,
  QrOrderStatusResponse,
  RealtimeSnapshotResponse,
  RevenueReportQueryParams,
  RevenueReportResponse,
  ServiceHealthResponse,
  StaffUserListResponse,
  StaffUserSummary,
  TableBillPreviewResponse,
  TableDto,
  TableListResponse,
  TableQrTokenResponse,
  UpdateMenuItemRequest,
  UpdateMenuStockRequest,
  UpdateMenuStockResponse,
  UpdateTableRequest,
  WsChannel,
} from "@/types/api";

export interface ServiceHealthProbeResult {
  service: BackendServiceName;
  ok: boolean;
  status?: number;
  detail?: string;
}

function resolveGatewayOrigin(): string {
  try {
    return new URL(ENV.apiBaseUrl).origin;
  } catch {
    return "https://localhost";
  }
}

/**
 * Probe all 5 backend microservice `/healthz` endpoints through the TLS gateway.
 */
export async function probeBackendServicesHealth(): Promise<
  ServiceHealthProbeResult[]
> {
  const gatewayOrigin = resolveGatewayOrigin();
  const targets: readonly {
    service: BackendServiceName;
    url: string;
    baseURL?: string;
  }[] = [
    { service: "auth-service", url: "/auth/healthz" },
    { service: "menu-stock-service", url: "/menu/healthz" },
    { service: "order-service", url: "/orders/healthz" },
    { service: "billing-reports-service", url: "/bills/healthz" },
    {
      service: "realtime-gateway",
      url: "/ws/healthz",
      baseURL: gatewayOrigin,
    },
  ];

  return Promise.all(
    targets.map(async (target): Promise<ServiceHealthProbeResult> => {
      try {
        const res = await apiClient.get<ServiceHealthResponse>(target.url, {
          baseURL: target.baseURL,
          timeout: 5_000,
        });
        const ok = res.data?.status === "ok";
        return {
          service: target.service,
          ok,
          status: res.status,
          detail: ok ? undefined : "Unexpected health payload",
        };
      } catch (error: unknown) {
        if (error instanceof ApiClientError) {
          return {
            service: target.service,
            ok: false,
            status: error.status,
            detail: error.detail,
          };
        }
        return {
          service: target.service,
          ok: false,
          detail: "Health probe failed",
        };
      }
    }),
  );
}

/**
 * Staff User Management API (`auth-service`).
 */
export const staffUsersApi = {
  async list(): Promise<StaffUserListResponse> {
    const { data } = await apiClient.get<StaffUserListResponse>("/auth/users");
    return data;
  },

  async create(payload: CreateStaffUserRequest): Promise<StaffUserSummary> {
    const { data } = await apiClient.post<StaffUserSummary>(
      "/auth/users",
      payload,
    );
    return data;
  },

  async deactivate(userId: string): Promise<DeactivateStaffUserResponse> {
    const { data } = await apiClient.delete<DeactivateStaffUserResponse>(
      `/auth/users/${userId}`,
    );
    return data;
  },
};

/**
 * Menu & Stock Management API (`menu-stock-service`).
 */
export const menuApi = {
  async list(params?: MenuQueryParams): Promise<MenuListResponse> {
    const { data } = await apiClient.get<MenuListResponse>("/menu", {
      params: buildMenuQueryParams(params),
    });
    return data;
  },

  async create(payload: CreateMenuItemRequest): Promise<MenuItemDto> {
    const { data } = await apiClient.post<MenuItemDto>("/menu", payload);
    return data;
  },

  async update(
    itemId: string,
    payload: UpdateMenuItemRequest,
  ): Promise<MenuItemDto> {
    const { data } = await apiClient.patch<MenuItemDto>(
      `/menu/${itemId}`,
      payload,
    );
    return data;
  },

  async updateStock(
    itemId: string,
    payload: UpdateMenuStockRequest,
  ): Promise<UpdateMenuStockResponse> {
    const { data } = await apiClient.patch<UpdateMenuStockResponse>(
      `/menu/${itemId}/stock`,
      payload,
    );
    return data;
  },
};

/**
 * Table Plan & Rotatable QR Token API (`menu-stock-service`).
 */
export const tablesApi = {
  async list(): Promise<TableListResponse> {
    const { data } = await apiClient.get<TableListResponse>("/tables");
    return data;
  },

  async create(payload: CreateTableRequest): Promise<TableDto> {
    const { data } = await apiClient.post<TableDto>("/tables", payload);
    return data;
  },

  async update(
    tableId: string,
    payload: UpdateTableRequest,
  ): Promise<TableDto> {
    const { data } = await apiClient.patch<TableDto>(
      `/tables/${tableId}`,
      payload,
    );
    return data;
  },

  async getQrToken(tableId: string): Promise<TableQrTokenResponse> {
    const { data } = await apiClient.get<TableQrTokenResponse>(
      `/tables/${tableId}/qr-token`,
    );
    return data;
  },

  async rotateQrToken(tableId: string): Promise<TableQrTokenResponse> {
    const { data } = await apiClient.post<TableQrTokenResponse>(
      `/tables/${tableId}/qr-token/rotate`,
    );
    return data;
  },
};

/**
 * Compliance & Security Audit Log API (`menu-stock-service`).
 */
export const auditApi = {
  async list(params?: AuditLogQueryParams): Promise<AuditLogListResponse> {
    const { data } = await apiClient.get<AuditLogListResponse>("/audit-logs", {
      params: buildAuditLogQueryParams({ ...params, format: "json" }),
    });
    return data;
  },

  async exportCsv(
    params?: Omit<AuditLogQueryParams, "format">,
  ): Promise<string> {
    const { data } = await apiClient.get<string>("/audit-logs", {
      params: buildAuditLogQueryParams({ ...params, format: "csv" }),
      responseType: "text",
    });
    return data;
  },
};

/**
 * Waiter Order Entry & KDS Lifecycle API (`order-service`).
 */
export const ordersApi = {
  async createWaiterOrder(
    payload: CreateWaiterOrderRequest,
    idempotencyKey: string = generateIdempotencyKey(),
  ): Promise<OrderResponse> {
    const { data } = await apiClient.post<OrderResponse>("/orders", payload, {
      headers: {
        "Idempotency-Key": idempotencyKey,
      },
    });
    return data;
  },

  async listKdsQueue(): Promise<KdsQueueResponse> {
    const { data } = await apiClient.get<KdsQueueResponse>("/orders/kds");
    return data;
  },

  async markPreparing(
    orderId: string,
  ): Promise<OrderStatusTransitionResponse> {
    const { data } = await apiClient.patch<OrderStatusTransitionResponse>(
      `/orders/${orderId}/preparing`,
    );
    return data;
  },

  async markReady(orderId: string): Promise<OrderStatusTransitionResponse> {
    const { data } = await apiClient.patch<OrderStatusTransitionResponse>(
      `/orders/${orderId}/ready`,
    );
    return data;
  },

  async markDelivered(
    orderId: string,
  ): Promise<OrderStatusTransitionResponse> {
    const { data } = await apiClient.patch<OrderStatusTransitionResponse>(
      `/orders/${orderId}/delivered`,
    );
    return data;
  },

  async cancel(
    orderId: string,
    payload: CancelOrderRequest,
  ): Promise<OrderStatusTransitionResponse> {
    const { data } = await apiClient.patch<OrderStatusTransitionResponse>(
      `/orders/${orderId}/cancel`,
      payload,
    );
    return data;
  },

  async getSnapshot(
    channels?: readonly WsChannel[],
  ): Promise<RealtimeSnapshotResponse> {
    const params =
      channels && channels.length > 0
        ? { channels: channels.join(",") }
        : undefined;
    const { data } = await apiClient.get<RealtimeSnapshotResponse>(
      "/orders/snapshot",
      params ? { params } : undefined,
    );
    return data;
  },
};

/**
 * Customer QR Self-Ordering Public API (`order-service`).
 */
export const qrApi = {
  async getMenu(token: string): Promise<QrMenuResponse> {
    const { data } = await apiClient.get<QrMenuResponse>(
      `/qr/${encodeURIComponent(token)}/menu`,
    );
    return data;
  },

  async createOrder(
    token: string,
    payload: CreateQrOrderRequest,
    idempotencyKey: string = generateIdempotencyKey(),
  ): Promise<OrderResponse> {
    const { data } = await apiClient.post<OrderResponse>(
      `/qr/${encodeURIComponent(token)}/orders`,
      payload,
      {
        headers: {
          "Idempotency-Key": idempotencyKey,
        },
      },
    );
    return data;
  },

  async getOrderStatus(
    token: string,
    orderId: string,
  ): Promise<QrOrderStatusResponse> {
    const { data } = await apiClient.get<QrOrderStatusResponse>(
      `/qr/${encodeURIComponent(token)}/orders/${orderId}`,
    );
    return data;
  },
};

/**
 * Cashier Billing & Manager Revenue Reporting API (`billing-reports-service`).
 */
export const billingApi = {
  async listActiveBills(): Promise<ActiveBillsResponse> {
    const { data } =
      await apiClient.get<ActiveBillsResponse>("/bills/active");
    return data;
  },

  async getTablePreview(tableId: string): Promise<TableBillPreviewResponse> {
    const { data } = await apiClient.get<TableBillPreviewResponse>(
      `/bills/table/${tableId}`,
    );
    return data;
  },

  async closeBill(payload: CloseBillRequest): Promise<ClosedBillResponse> {
    const { data } = await apiClient.post<ClosedBillResponse>(
      "/bills/close",
      payload,
    );
    return data;
  },

  async getClosedBill(billId: string): Promise<ClosedBillResponse> {
    const { data } = await apiClient.get<ClosedBillResponse>(
      `/bills/${billId}`,
    );
    return data;
  },

  async listHistory(
    params?: BillHistoryQueryParams,
  ): Promise<BillHistoryResponse> {
    const { data } = await apiClient.get<BillHistoryResponse>(
      "/bills/history",
      {
        params: buildBillHistoryQueryParams(params),
      },
    );
    return data;
  },

  async getRevenueReport(
    params?: RevenueReportQueryParams,
  ): Promise<RevenueReportResponse> {
    const { data } = await apiClient.get<RevenueReportResponse>(
      "/reports/revenue",
      {
        params: buildRevenueReportQueryParams(params),
      },
    );
    return data;
  },
};
