import { useEffect } from "react";
import {
  BrowserRouter,
  Navigate,
  Route,
  Routes,
  useNavigate,
} from "react-router-dom";
import { AppShell } from "@/components/AppShell";
import { ProtectedRoute } from "@/components/ProtectedRoute";
import { QrShell } from "@/components/QrShell";
import { ToastProvider } from "@/components/ui";
import { registerUnauthorizedHandler } from "@/lib/apiClient";
import { getAuthenticatedUser, getRoleHomeRoute } from "@/lib/auth";
import { STAFF_ROUTE_ROLES } from "@/lib/routeAccess";
import { LoginPage } from "@/pages/LoginPage";
import {
  CashierView,
  KdsView,
  ManagerView,
  QrOrderView,
  WaiterView,
} from "@/pages/RouteViews";

function RootRedirect() {
  const user = getAuthenticatedUser();
  if (!user) {
    return <Navigate to="/login" replace />;
  }
  return <Navigate to={getRoleHomeRoute(user.role)} replace />;
}

function AppRoutes() {
  const navigate = useNavigate();

  useEffect(() => {
    registerUnauthorizedHandler(() => {
      navigate("/login", { replace: true });
    });
    return () => registerUnauthorizedHandler(null);
  }, [navigate]);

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
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

export function App() {
  return (
    <BrowserRouter>
      <ToastProvider>
        <AppRoutes />
      </ToastProvider>
    </BrowserRouter>
  );
}

export default App;
