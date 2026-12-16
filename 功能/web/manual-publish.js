'use strict';

async function prepareManualPublishPackage(assetIds, platform) {
  const response = await fetch('/api/manual-publish/prepare', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({assetIds, platform}),
  });
  if (!response.ok) {
    const result = await response.json();
    throw new Error(result.error || '准备失败');
  }
  if (!(response.headers.get('Content-Type') || '').includes('application/zip')) {
    const result = await response.json();
    return `已保存 ${result.files.length} 张图片和文案.txt：${result.directory}`;
  }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = '手动发布素材.zip';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
  return '图片与文案已交给浏览器下载为压缩包，请在下载文件夹中解压。';
}
