import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
} from "react-router-dom";
import { AppShell } from "@/components/AppShell";
import { ProtectedRoute } from "@/components/ProtectedRoute";
import { QrShell } from "@/components/QrShell";
import { LoadingState, ToastProvider } from "@/components/ui";
import { AuthProvider, useAuth } from "@/context/AuthContext";
import { RealtimeProvider } from "@/context/RealtimeContext";
import { getRoleHomeRoute } from "@/lib/auth";
import { ENV } from "@/lib/env";
import { STAFF_ROUTE_ROLES } from "@/lib/routeAccess";
import { WS_DEBUG_ROUTE } from "@/lib/wsDebugHarness";
import { LoginPage } from "@/pages/LoginPage";
import {
  CashierView,
  KdsView,
  ManagerView,
  QrOrderView,
  WaiterView,
} from "@/pages/RouteViews";
import { WsDebugHarnessPage } from "@/pages/WsDebugHarnessPage";

function RootRedirect() {
  const { user, isInitializing } = useAuth();
  if (isInitializing && !user) {
    return <LoadingState label="Restoring session..." />;
  }
  if (!user) {
    return <Navigate to="/login" replace />;
  }
  return <Navigate to={getRoleHomeRoute(user.role)} replace />;
}

function AppRoutes() {
  return (
    <Routes>
      <Route element={<QrShell />}>
        <Route path="/qr/:token" element={<QrOrderView />} />
      </Route>
      <Route element={<AppShell />}>
        <Route path="/" element={<RootRedirect />} />
        <Route path="/login" element={<LoginPage />} />
        <Route
          path="/waiter"
          element={
            <ProtectedRoute allowedRoles={STAFF_ROUTE_ROLES["/waiter"]}>
              <WaiterView />
            </ProtectedRoute>
          }
        />
        <Route
          path="/kds"
          element={
            <ProtectedRoute allowedRoles={STAFF_ROUTE_ROLES["/kds"]}>
              <KdsView />
            </ProtectedRoute>
          }
        />
        <Route
          path="/cashier"
          element={
            <ProtectedRoute allowedRoles={STAFF_ROUTE_ROLES["/cashier"]}>
              <CashierView />
            </ProtectedRoute>
          }
        />
        <Route
          path="/manager"
          element={
            <ProtectedRoute allowedRoles={STAFF_ROUTE_ROLES["/manager"]}>
              <ManagerView />
            </ProtectedRoute>
          }
        />
        {ENV.wsDebugEnabled && (
          <Route
            path={WS_DEBUG_ROUTE}
            element={
              <ProtectedRoute
                allowedRoles={["waiter", "chef", "cashier", "manager"]}
              >
                <WsDebugHarnessPage />
              </ProtectedRoute>
            }
          />
        )}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <ToastProvider>
        <AuthProvider>
          <RealtimeProvider>
            <AppRoutes />
          </RealtimeProvider>
        </AuthProvider>
      </ToastProvider>
    </BrowserRouter>
  );
}

export default App;
