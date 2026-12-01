using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Windows.Foundation;

namespace Aredoko_WinUI;

/// <summary>
/// Lightweight horizontal wrapping panel for WinUI 3 action toolbars, badges, and pills.
/// </summary>
public sealed class FlowWrapPanel : Panel
{
    public static readonly DependencyProperty HorizontalSpacingProperty =
        DependencyProperty.Register(
            nameof(HorizontalSpacing),
            typeof(double),
            typeof(FlowWrapPanel),
            new PropertyMetadata(8d, OnSpacingChanged));

    public static readonly DependencyProperty VerticalSpacingProperty =
        DependencyProperty.Register(
            nameof(VerticalSpacing),
            typeof(double),
            typeof(FlowWrapPanel),
            new PropertyMetadata(8d, OnSpacingChanged));

    public double HorizontalSpacing
    {
        get => (double)GetValue(HorizontalSpacingProperty);
        set => SetValue(HorizontalSpacingProperty, value);
    }

    public double VerticalSpacing
    {
        get => (double)GetValue(VerticalSpacingProperty);
        set => SetValue(VerticalSpacingProperty, value);
    }

    /// <summary>
    /// Total desired width if all visible children were placed on a single line.
    /// Useful for toolbar wrap calculations without oscillation.
    /// </summary>
    public double SingleLineDesiredWidth { get; private set; }

    private static void OnSpacingChanged(DependencyObject d, DependencyPropertyChangedEventArgs e)
    {
        if (d is FlowWrapPanel panel)
            panel.InvalidateMeasure();
    }

    protected override Size MeasureOverride(Size availableSize)
    {
        var hSpacing = Math.Max(0, HorizontalSpacing);
        var vSpacing = Math.Max(0, VerticalSpacing);
        var maxWidth = availableSize.Width;
        var finiteWidth = !double.IsInfinity(maxWidth);
        var childConstraint = new Size(finiteWidth ? Math.Max(0, maxWidth) : double.PositiveInfinity, double.PositiveInfinity);

        double singleLineW = 0;
        double lineWidth = 0;
        double lineHeight = 0;
        double maxUsedWidth = 0;
        double totalHeight = 0;
        var visibleCount = 0;

        foreach (var child in Children)
        {
            if (child.Visibility == Visibility.Collapsed)
                continue;

            child.Measure(childConstraint);
            var w = child.DesiredSize.Width;
            var h = child.DesiredSize.Height;

            singleLineW += (visibleCount > 0 ? hSpacing : 0) + w;
            visibleCount++;

            if (finiteWidth && lineWidth > 0 && lineWidth + hSpacing + w > maxWidth)
            {
                totalHeight += lineHeight + vSpacing;
                maxUsedWidth = Math.Max(maxUsedWidth, lineWidth);
                lineWidth = w;
                lineHeight = h;
            }
            else
            {
                lineWidth = lineWidth > 0 ? lineWidth + hSpacing + w : w;
                lineHeight = Math.Max(lineHeight, h);
            }
        }

        if (visibleCount > 0)
        {
            totalHeight += lineHeight;
            maxUsedWidth = Math.Max(maxUsedWidth, lineWidth);
        }

        SingleLineDesiredWidth = singleLineW;
        return new Size(finiteWidth ? Math.Min(maxWidth, maxUsedWidth) : maxUsedWidth, totalHeight);
    }

    protected override Size ArrangeOverride(Size finalSize)
    {
        var hSpacing = Math.Max(0, HorizontalSpacing);
        var vSpacing = Math.Max(0, VerticalSpacing);
        var maxWidth = finalSize.Width;

        var lines = new List<List<(UIElement Child, double Width, double Height)>>();
        var currentLine = new List<(UIElement Child, double Width, double Height)>();
        double lineWidth = 0;

        foreach (var child in Children)
        {
            if (child.Visibility == Visibility.Collapsed)
                continue;

            var w = child.DesiredSize.Width;
            var h = child.DesiredSize.Height;

            if (lineWidth > 0 && lineWidth + hSpacing + w > maxWidth)
            {
                lines.Add(currentLine);
                currentLine = [(child, w, h)];
                lineWidth = w;
            }
            else
            {
                currentLine.Add((child, w, h));
                lineWidth = lineWidth > 0 ? lineWidth + hSpacing + w : w;
            }
        }

        if (currentLine.Count > 0)
            lines.Add(currentLine);

        double y = 0;
        for (var i = 0; i < lines.Count; i++)
        {
            var line = lines[i];
            double rowHeight = 0;
            foreach (var item in line)
                rowHeight = Math.Max(rowHeight, item.Height);

            double x = 0;
            foreach (var (child, w, h) in line)
            {
                var available = Math.Max(0, maxWidth - x);
                var arrangeW = Math.Min(w, available);
                double yOffset = 0;
                var arrangeH = h;

                if (child is FrameworkElement fe)
                {
                    switch (fe.VerticalAlignment)
                    {
                        case VerticalAlignment.Stretch:
                            arrangeH = rowHeight;
                            break;
                        case VerticalAlignment.Bottom:
                            yOffset = Math.Max(0, rowHeight - h);
                            break;
                        case VerticalAlignment.Center:
                            yOffset = Math.Max(0, (rowHeight - h) / 2.0);
                            break;
                    }
                }

                child.Arrange(new Rect(x, y + yOffset, arrangeW, arrangeH));
                x += w + hSpacing;
            }

            y += rowHeight + (i + 1 < lines.Count ? vSpacing : 0);
        }

        return finalSize;
    }
}
