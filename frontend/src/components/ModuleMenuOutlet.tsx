import { Navigate, Outlet } from 'react-router-dom';
import { Skeleton } from '@/components/ui/skeleton';
import type { MenuGuardVerdict } from '@/lib/menuUtils';

/**
 * 布局主区的 Outlet 替身：按菜单守卫结论决定渲染什么。
 *
 * - loading：权限清单未就绪 → 骨架。**不能**先渲染 Outlet：无权限页会先画出来再被跳走。
 * - redirect：跳第一个有权限的菜单项（模块内没有可进项时跳「有权限清单里第一个」跨模块项；
 *   整个清单都空才由守卫给到首页）。
 * - allow：正常渲染子路由。
 */
export default function ModuleMenuOutlet({ verdict }: { verdict: MenuGuardVerdict }) {
  if (verdict.state === 'loading') {
    return (
      <div className="space-y-3" role="status" aria-busy="true">
        <Skeleton className="h-8 w-56" />
        <Skeleton className="h-4 w-96 max-w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  if (verdict.state === 'redirect') return <Navigate to={verdict.to} replace />;
  return <Outlet />;
}
